// W4: Response Language, Jev default config, engine_policy.cli_paths / proxy_ids, clean skill sync.
// Runs against the compiled mod (mods/claude-mod/dist): `npm run build` there first.
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { cleanEnv, stripInheritedEnv } = require('./helpers/env');

const ROOT = path.resolve(__dirname, '..');
const DIST = path.join(ROOT, 'mods/claude-mod/dist');
const ssot = require(path.join(ROOT, 'scripts/render-harness.cjs'));
const ne = require(path.join(DIST, 'supervisor/ninerouterEnv.js'));
const cb = require(path.join(DIST, 'supervisor/cliBackends.js'));
const { AutoSkillLearner } = require(path.join(DIST, 'skills/autoSkillLearner.js'));
const indexSrc = fs.readFileSync(path.join(DIST, 'index.js'), 'utf8');
const jevSrc = fs.readFileSync(path.join(DIST, 'supervisor/jevJobPick.js'), 'utf8');
const THAI = /[\u0E00-\u0E7F]/;

// A swarm worker inherits SANTA_SWARM=1 and the developer's shell may export SANTAWORK_* overrides.
stripInheritedEnv();

const tmp = prefix => fs.mkdtempSync(path.join(os.tmpdir(), prefix));
const writeJson = (file, obj) => fs.writeFileSync(file, JSON.stringify(obj));

// process.env for the duration of fn (defaultSkillSources reads process.env directly)
function withEnv(vars, fn) {
  const saved = Object.keys(vars).map(k => [k, process.env[k]]);
  Object.assign(process.env, vars);
  try { return fn(); } finally {
    for (const [k, v] of saved) (v === undefined ? delete process.env[k] : (process.env[k] = v));
  }
}

const santaHome = (prefix, config) => {
  const home = tmp(prefix);
  const env = { HOME: home, SANTAWORK_HOME: path.join(home, '.santawork') };
  fs.mkdirSync(env.SANTAWORK_HOME, { recursive: true });
  if (config) writeJson(path.join(env.SANTAWORK_HOME, 'config.json'), config);
  return { home, env };
};

test('response language: English by default, option > env > config, Auto follows the user', () => {
  const { env } = santaHome('sw-lang-');
  assert.equal(ssot.responseLanguage({ env }), 'English');
  assert.equal(ne.responseLanguage(env), 'English');
  const configured = santaHome('sw-lang-cfg-', { response_language: ' Thai ' }).env;
  assert.equal(ssot.responseLanguage({ env: configured }), 'Thai');
  assert.equal(ne.responseLanguage(configured), 'Thai');
  const fromEnv = { ...configured, SANTAWORK_RESPONSE_LANGUAGE: 'Japanese' };
  assert.equal(ssot.responseLanguage({ env: fromEnv }), 'Japanese');
  assert.equal(ssot.responseLanguage({ env: fromEnv, responseLanguage: 'Korean' }), 'Korean');
  assert.equal(ne.responseLanguage(fromEnv), 'Japanese');
  for (const auto of ['Auto', 'auto', ' AUTO ']) {
    assert.equal(ssot.responseLanguage({ env: { ...env, SANTAWORK_RESPONSE_LANGUAGE: auto } }), "the user's language");
    assert.equal(ne.responseLanguage({ ...env, SANTAWORK_RESPONSE_LANGUAGE: auto.toLowerCase() }), 'auto');
  }
});

test('{response_language} is filled in the rendered policy: never a placeholder, never forced Thai', () => {
  const opts = language => ({ cwd: os.tmpdir(), noProject: true, santaCli: path.join(DIST, 'index.js'),
                              env: { ...cleanEnv(), SANTAWORK_RESPONSE_LANGUAGE: language } });
  const english = ssot.renderBossSystemPrompt('claude', opts('English'));
  assert.match(english, /reply in English/);
  assert.match(ssot.renderBossSystemPrompt('claude', opts('Japanese')), /reply in Japanese/);
  for (const harness of ['claude', 'agy', 'codex', 'pi', 'zcode']) {
    const text = ssot.renderBossSystemPrompt(harness, opts('Thai'));
    assert.match(text, /reply in Thai/, harness);
    assert.doesNotMatch(text, /\{response_language\}/, harness);
  }
  // the same text through the Python bridge
  const py = spawnPython(['--render-prompt', '--no-project', '--harness', 'claude'], opts('Japanese').env);
  assert.match(py, /reply in Japanese/);
  assert.equal(py, english.replace(/English/g, 'Japanese').trimEnd());
});

function spawnPython(args, env) {
  const { spawnSync } = require('node:child_process');
  const r = spawnSync('.venv/bin/python', [path.join(ROOT, 'scripts/boss_policy.py'), ...args],
                      { cwd: ROOT, env, encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
  return r.stdout.trimEnd();
}

test('no Thai in the templates, the rendered commands or the rendered skill docs', () => {
  const files = ['boss-policy.json', 'harnesses.json', 'prompts.json'].map(n => path.join(ROOT, 'templates', n));
  for (const dir of ['templates/skills', 'mods/claude-mod/commands',
                     ...['antigravity', 'codex', 'pi', 'zcode'].map(m => `mods/${m}-mod/skills`)]) {
    const walk = d => fs.readdirSync(d, { withFileTypes: true }).flatMap(e =>
      e.isDirectory() ? walk(path.join(d, e.name)) : /\.(md|tmpl)$/.test(e.name) ? [path.join(d, e.name)] : []);
    files.push(...walk(path.join(ROOT, dir)));
  }
  assert.ok(files.length > 50);
  for (const f of files) assert.doesNotMatch(fs.readFileSync(f, 'utf8'), THAI, path.relative(ROOT, f));
  assert.match(ssot.renderSkillMarkdown('claude', 'sync'), /SANTAWORK_SCAN_HARNESS_SKILLS=1/);
});

test('engine_policy.cli_paths: SANTA_<CLI>_BIN > configured path > PATH > ~/.local/bin; a broken configured path wins', () => {
  const home = tmp('sw-cli-');
  const bin = path.join(home, 'bin');
  fs.mkdirSync(bin);
  fs.writeFileSync(path.join(bin, 'maki'), '#!/bin/sh\n', { mode: 0o755 });
  const cfg = path.join(home, 'santawork.json');
  writeJson(cfg, { engine_policy: { cli_paths: { pi: '~/bin/pi', maki: '' } } });
  const env = { HOME: home, SANTAWORK_CONFIG: cfg, PATH: '' };
  assert.equal(ne.configuredCliPath('pi', env), path.join(home, 'bin', 'pi'));
  assert.equal(ne.configuredCliPath('maki', env), undefined, 'blank = not configured');
  assert.equal(cb.resolvePiBinary(env), path.join(home, 'bin', 'pi'));
  assert.equal(cb.hasPiBinary(env), false, 'configured but missing: reported missing, not replaced');
  assert.equal(cb.resolveMakiBinary(env), 'maki');
  assert.equal(cb.hasMakiBinary(env), false);
  assert.equal(cb.resolveMakiBinary({ ...env, PATH: bin }), path.join(bin, 'maki'));
  assert.equal(cb.hasMakiBinary({ ...env, PATH: bin }), true);
  const fromEnv = { ...env, PATH: bin, SANTA_PI_BIN: path.join(bin, 'maki') };
  assert.equal(cb.resolvePiBinary(fromEnv), path.join(bin, 'maki'), 'SANTA_PI_BIN beats cli_paths');
  fs.writeFileSync(path.join(bin, 'pi'), '#!/bin/sh\n', { mode: 0o755 });
  assert.equal(cb.resolvePiBinary({ ...env, PATH: bin }), path.join(home, 'bin', 'pi'), 'cli_paths beats PATH');
  assert.equal(cb.hasPiBinary({ ...env, PATH: bin }), true);
  assert.equal(cb.resolvePiBinary({ ...env, SANTAWORK_CONFIG: path.join(home, 'missing.json') }), 'pi', 'no config, no PATH, no ~/.local/bin');
});

test('custom provider proxy_ids route pi through the SantaWork provider gateway; [] goes direct', () => {
  const { home, env } = santaHome('sw-gw-');
  env.SANTAWORK_SERVER_URL = 'http://127.0.0.1:19898';
  writeJson(path.join(env.SANTAWORK_HOME, 'provider-secrets.json'),
            { providers: { openrouter: { api_key: 'sk-or-SECRET' } }, gateway_token: 'gw-SECRET' });
  const badge = { provider: 'openrouter', model: 'gpt-5', effort: 'medium', backend: 'custom' };
  const base = { id: 'openrouter', api_format: 'openai-completions', base_url: 'https://openrouter.example/api' };
  const piHome = cp => JSON.parse(fs.readFileSync(path.join(cb.preparePiAgentDir(badge, { home, env, customProvider: cp }).agentDir,
                                                               'models.json'), 'utf8')).providers.openrouter;
  const routed = piHome({ ...base, proxy_ids: ['sw-pool'] });
  assert.equal(routed.baseUrl, 'http://127.0.0.1:19898/api/provider-gateway/openrouter');
  assert.equal(piHome({ ...base, proxy_ids: [] }).baseUrl, base.base_url);
  assert.equal(piHome(base).baseUrl, base.base_url);
});

test('skill sources: ~/.santawork/skills/own + SANTAWORK_SKILL_SOURCES by default; harness skills need SANTAWORK_SCAN_HARNESS_SKILLS=1', () => {
  const home = tmp('sw-skills-');
  const own = path.join(home, '.santawork', 'skills', 'own');
  const claude = path.join(home, '.claude', 'skills');
  fs.mkdirSync(claude, { recursive: true });
  const base = { HOME: home, SANTAWORK_HOME: path.join(home, '.santawork') };
  assert.deepEqual(withEnv(base, () => AutoSkillLearner.defaultSkillSources()), [own]);
  assert.deepEqual(withEnv({ ...base, SANTAWORK_SKILL_SOURCES: '/a::/b' }, () => AutoSkillLearner.defaultSkillSources()), [own, '/a', '/b']);
  assert.deepEqual(withEnv({ ...base, SANTACLAUDE_SKILL_SOURCES: '/legacy' }, () => AutoSkillLearner.defaultSkillSources()), [own]);
  const opted = withEnv({ ...base, SANTAWORK_SCAN_HARNESS_SKILLS: '1', SANTAWORK_SKILL_SOURCES: '/a', SANTACLAUDE_SKILL_SOURCES: '/legacy' },
                        () => AutoSkillLearner.defaultSkillSources());
  assert.deepEqual(opted, [claude, own, '/legacy', '/a']);
});

test('runner bundle: language line, [SantaWork Active Skill] marker, opt-in auto sync, Jev routes without the key gate', () => {
  assert.match(indexSrc, /\[Human Response Language: Reply to the user in \$\{/);
  assert.match(indexSrc, /\[SantaWork Active Skill: \$\{/);
  assert.match(indexSrc, /auto_sync_skills === true/);
  assert.doesNotMatch(jevSrc, /typesafe_key_missing/);
  for (const route of ['opencode', '9router', 'typesafe', 'custom']) assert.ok(jevSrc.includes(`'${route}'`), route);
});

test('checked-in santawork configs: English, OpenCode Free Jev, engine_policy.cli_paths, proxy_pool', () => {
  for (const name of ['santawork-default.json', 'santawork-example.json']) {
    const cfg = JSON.parse(fs.readFileSync(path.join(ROOT, 'config', name), 'utf8'));
    assert.equal(cfg.response_language, 'English', name);
    assert.deepEqual([cfg.jev.provider, cfg.jev.endpoint, cfg.jev.model],
                     ['opencode', 'https://opencode.ai/zen/v1/systemone', 'jev-1.13-free'], name);
    assert.deepEqual(Object.keys(cfg.engine_policy.cli_paths).sort(), ['maki', 'pi'], name);
    assert.deepEqual(cfg.proxy_pool, [], name);
  }
  const helper = fs.readFileSync(path.join(ROOT, 'mods/claude-mod/scripts/jev_job_pick.py'), 'utf8');
  assert.match(helper, /DEFAULT_JEV_PROVIDER = "opencode"/);
  assert.match(helper, /OPENCODE_ENDPOINT = "https:\/\/opencode\.ai\/zen\/v1\/systemone"/);
});

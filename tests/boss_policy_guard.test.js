const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync } = require('child_process');
const { cleanEnv } = require('./helpers/env');
const dist = process.env.SANTA_TEST_DIST || path.join(__dirname, '..', 'mods/claude-mod', 'dist');
const { fillBraces, loadPrompts } = require('../scripts/render-harness.cjs');
const { memoryPolicy } = loadPrompts();
const prefix = `node "${path.join(dist, 'index.js')}"`;
const policy = fillBraces(memoryPolicy.boss, { cli: prefix, where: 'project "santaclaude"', skill_tail: memoryPolicy.skillTail.claude });

test('boss policy names every literal CLI operation', () => {
  for (const text of [' scan --pattern', ' review approve', '--supersedes', ' forget ']) assert.ok(policy.includes(text), text);
  assert.doesNotMatch(policy, /\$N|`/);
  assert.equal(policy.split(prefix).length, 2);
  assert.match(memoryPolicy.swarm, /read-only/);
  assert.doesNotMatch(memoryPolicy.swarm, / remember | forget |\{cli\}/);
});

test('every policy command passes the real boss guard', t => {
  const guard = path.join(os.homedir(), '.claude/hooks/boss-mode-guard.py');
  if (!fs.existsSync(guard)) return t.skip('boss-mode-guard.py not present');
  const home = fs.mkdtempSync(path.join(os.tmpdir(), 'policy-guard-'));
  const cwd = path.join(home, 'projects', 'SantaClaude');
  fs.mkdirSync(cwd, { recursive: true });
  const env = cleanEnv({ HOME: home });
  delete env.SANTA_SWARM;
  delete env.SANTACLAUDE_PLANS_DIR;
  const commands = [...policy.matchAll(/: ((?:remember|forget|review|scan) .*?)(?=\. (?:Delete|Approve|Scan|Use))/g)]
    .map(m => `${prefix} ${m[1]}`);
  assert.equal(commands.length, 4);
  const accountHome = require('child_process').execFileSync('python3', ['-c',
    'import os,pwd; print(os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir))'], { env, encoding: 'utf8' }).trim();
  const entries = [
    path.join(accountHome, 'projects/SantaClaude/mods/claude-mod/dist/index.js'),
    path.join(accountHome, 'projects/SantaClaude/.worktrees/guard-fixture/mods/claude-mod/dist/index.js'),
    path.join(accountHome, '.claude/plugins/cache/santaclaude/santaclaude/guard-fixture/dist/index.js'),
  ];
  const runGuard = command => {
    const result = spawnSync('python3', [guard], { encoding: 'utf8', env,
      input: JSON.stringify({ tool_name: 'Bash', tool_input: { command, run_in_background: false }, cwd }) });
    assert.equal(result.status, 0, result.stderr);
    return result.stdout.trim();
  };
  for (const template of commands) {
    const command = template.replace(/\[[^\]]*\]/g, '').replace(/<[^>]+>/g, 'sample');
    // Test command grammar at trusted installations, independently of this build's location.
    for (const entry of entries) {
      const installed = command.replace(prefix, `node "${entry}"`);
      assert.equal(runGuard(installed), '', installed);
    }
    const untrusted = command.replace(prefix, 'node "/tmp/untrusted/mods/claude-mod/dist/index.js"');
    assert.match(runGuard(untrusted), /"permissionDecision": "deny"/, untrusted);
  }
});

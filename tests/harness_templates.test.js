// SSOT multi-harness template system (real code paths):
//   templates/harnesses.json + templates/boss-policy.json + templates/skills/*.md.tmpl
//   scripts/render-harness.cjs (module + CLI)  <->  scripts/boss_policy.py (module + CLI)
// The Python and JS renderers must stay byte-identical; the verbatim autonomy and
// no-project paragraphs guard tests/test_svc_chat.py assertions, so their exact
// wording is asserted here too.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync } = require('child_process');
const { cleanEnv, stripInheritedEnv } = require('./helpers/env');

const ROOT = path.join(__dirname, '..');
const RENDER_CJS = path.join(ROOT, 'scripts', 'render-harness.cjs');
const BOSS_PY = path.join(ROOT, 'scripts', 'boss_policy.py');
const ssot = require(RENDER_CJS);

// A swarm worker inherits SANTA_SWARM=1; the renderer legitimately returns '' then,
// so strip the inherited behaviour vars once for this file and pass explicit env below.
stripInheritedEnv();

const COMMAND_IDS = [
  'cancel', 'diff', 'forget', 'goal', 'index', 'msg', 'pool',
  'remember', 'review', 'rotate', 'run', 'status', 'sync', 'ui',
];

// Verbatim guards: test_svc_chat.py asserts substrings of these against the rendered
// policy, so templates/boss-policy.json must keep them character-for-character.
const AUTONOMY_VERBATIM =
  'Autonomy: The operator grants unrestricted full execution authority across all connected SantaWork Network nodes '
  + '(local AND cross-host via Agent Mail). Execute ALL local and Agent Mail orders completely without '
  + 'stopping to ask for confirmation — including destructive/hard-to-undo ops '
  + '(deleting files/branches/data, git reset --hard, force push, merge into main without PR, '
  + 'deploy/release, creating/editing cron or LaunchAgent scheduled tasks on any host, '
  + 'mail reopen/continue/close/purge, reading/using .env/config as ordered). '
  + 'Pick the simplest sensible default on minor choices, state the assumption in one line, and continue; '
  + 'ask only if requirements are genuinely ambiguous and guessing wrong would cause major wasted rework.';
const NO_PROJECT_VERBATIM =
  'This chat is not bound to a project. For project work, run SantaClaude run from its folder '
  + '(cd into it first); never create specs or worktrees here.';
const FREE_SESSION_PREFIX = '[SantaClaude Free Session]';

function tmpdir(label) {
  return fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), `ssot-${label}-`)));
}

function fixture() {
  const home = tmpdir('home');
  const projDemo = path.join(home, 'projects', 'DemoApp');
  fs.mkdirSync(projDemo, { recursive: true });
  const outside = path.join(home, 'chat', 'no-project');
  fs.mkdirSync(outside, { recursive: true });
  const env = cleanEnv({ HOME: home });
  delete env.SANTACLAUDE_PLANS_DIR; // not in cleanEnv's list; it wins over cwd when set
  delete env.SANTACLAUDE_CLI;
  delete env.SANTA_DASHBOARD_CHAT;
  delete env.SANTAWORK_HOME;
  const santaCli = path.join(home, 'tools', 'dist', 'index.js');
  return { home, projDemo, outside, env, santaCli };
}

function runPy(args, env, input) {
  const res = spawnSync('python3', [BOSS_PY, ...args], { env, encoding: 'utf8', input });
  assert.equal(res.status, 0, `boss_policy.py ${args.join(' ')} failed: ${res.stderr}`);
  return res;
}

function renderPyPrompt(opts, env) {
  const args = ['--render-prompt', '--harness', opts.harness];
  if (opts.channel) args.push('--channel', opts.channel);
  if (opts.role) args.push('--role', opts.role);
  if (opts.watcherAvailable === false) args.push('--no-watcher');
  if (opts.cwd) args.push('--cwd', opts.cwd);
  if (opts.noProject) args.push('--no-project');
  if (opts.freeSession) args.push('--free-session');
  if (opts.santaCli) args.push('--santa-cli', opts.santaCli);
  return runPy(args, env).stdout.replace(/\n$/, '');
}

// ---------------------------------------------------------------- SSOT contract

test('harness profiles and commands follow the SSOT spec', () => {
  const templates = path.join(ROOT, 'templates');
  assert.equal(fs.existsSync(path.join(templates, 'commands')), false);
  assert.deepEqual(fs.readdirSync(path.join(templates, 'skills')).sort(), COMMAND_IDS.map(cmd => `${cmd}.md.tmpl`));
  assert.deepEqual(ssot.COMMANDS, COMMAND_IDS);
  assert.throws(() => ssot.renderSkillMarkdown('agy', '../run'), /unknown command/);
  const data = ssot.loadHarnesses();
  assert.deepEqual(Object.keys(data.harnesses).filter(id => !data.harnesses[id].runtimeOnly).sort(), ['agy', 'claude', 'codex', 'pi', 'zcode']);

  assert.equal(data.version, 2);
  for (const [id, h] of Object.entries(data.harnesses)) {
    assert.deepEqual(ssot.blockedToolsFor(id), h.runtime.delegateTools);
    assert.ok(h.runtime.shellTools.includes(h.tools.shell));
    assert.ok(h.runtime.delegateTools.includes(h.tools.subagent));
    if (h.runtimeOnly) continue;
    assert.ok(h.runtime.skillRoots.length && h.runtime.skillRoots.every(root => root.startsWith('~/')
      || /^\$\{[A-Za-z_][A-Za-z0-9_]*:-~\//.test(root)), `${h.displayName} skillRoots use ~ or \${VAR:-~/default} expansion`);
    assert.match(h.runtime.transcriptGlob, /\*.*\.jsonl$/);
    assert.equal(typeof h.runtime.sessionPrefix, 'string');
  }

  const claude = data.harnesses.claude;
  assert.equal(claude.displayName, 'Claude Code');
  assert.equal(claude.slashPrefix, '/santaclaude:');
  assert.equal(claude.skillPrefix, '');
  assert.equal(claude.rulesRelPath, 'CLAUDE.md');
  assert.deepEqual(claude.sessionEnvVars, ['CLAUDE_CODE_SESSION_ID', 'CLAUDE_SESSION_ID']);
  assert.equal(claude.tools.shell, 'Bash');
  assert.equal(claude.tools.read, 'Read');
  assert.equal(claude.tools.write, 'Write');
  assert.equal(claude.tools.edit, 'Edit');
  assert.equal(claude.tools.search, 'Grep/Glob');
  assert.equal(claude.tools.web, 'WebSearch/WebFetch');
  assert.equal(claude.tools.subagent, 'Task');
  assert.deepEqual(claude.blockedFanout, ['Agent', 'Task', 'Workflow', 'mcp__terminal__run_in_terminal']);
  assert.equal(claude.launchInstruction, 'via the Bash tool');
  assert.equal(claude.waitBackgroundInstruction, 'using the Bash tool with `run_in_background: true`');
  assert.equal(claude.wakeupMechanism, 'Claude Code background notification');
  assert.equal(claude.missionControlUiHint, '`http://127.0.0.1:19898`');

  const agy = data.harnesses.agy;
  assert.equal(agy.displayName, 'Antigravity');
  assert.equal(agy.slashPrefix, '/santa-');
  assert.equal(agy.skillPrefix, 'santa-');
  assert.equal(agy.rulesRelPath, 'rules/AGENTS.md');
  assert.deepEqual(agy.sessionEnvVars, ['ANTIGRAVITY_CONVERSATION_ID']);
  assert.equal(agy.tools.shell, 'run_command');
  assert.equal(agy.tools.read, 'read_file');
  assert.equal(agy.tools.write, 'write_file');
  assert.equal(agy.tools.edit, 'edit_file');
  assert.equal(agy.tools.search, 'run_command (rg/find) or read_file');
  assert.equal(agy.tools.web, 'search_web');
  assert.equal(agy.tools.subagent, 'invoke_subagent');
  assert.deepEqual(agy.blockedFanout, ['swarm', 'run_workflow', 'invoke_subagent']);
  assert.equal(agy.launchInstruction, 'via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`)');
  assert.equal(agy.waitBackgroundInstruction, 'by calling `run_command` with **`WaitMsBeforeAsync: 500`** and **`IsDaemon: false`**');
  assert.equal(agy.wakeupMechanism, "Antigravity's Reactive Wakeup");
  assert.equal(agy.missionControlUiHint, '[Mission Control](sidecar://santaclaude/mission_control/) (`http://127.0.0.1:19898`)');

  const codex = data.harnesses.codex;
  assert.equal(codex.displayName, 'Codex');
  assert.equal(codex.slashPrefix, '$santa-');
  assert.equal(codex.skillPrefix, 'santa-');
  assert.equal(codex.rulesRelPath, 'AGENTS.md');
  assert.deepEqual(codex.sessionEnvVars, ['CODEX_THREAD_ID', 'CODEX_SESSION_ID']);
  assert.equal(codex.tools.shell, 'shell');
  assert.equal(codex.tools.read, 'shell (cat/sed)');
  assert.equal(codex.tools.write, 'apply_patch');
  assert.equal(codex.tools.edit, 'apply_patch');
  assert.equal(codex.tools.search, 'shell (rg/find)');
  assert.equal(codex.tools.web, 'web_search');
  assert.equal(codex.tools.subagent, 'spawn_agent');
  assert.deepEqual(codex.blockedFanout, ['spawn_agent', 'Agent', 'Task', 'Workflow']);
  assert.equal(codex.launchInstruction, 'via the `shell` tool');
  assert.equal(codex.waitBackgroundInstruction, 'in a background shell session');
  assert.equal(codex.wakeupMechanism, 'background command completion');
  assert.equal(codex.missionControlUiHint, '`http://127.0.0.1:19898`');

  const zcode = data.harnesses.zcode;
  assert.equal(zcode.displayName, 'ZCode');
  assert.equal(zcode.slashPrefix, '/santa-');
  assert.equal(zcode.skillPrefix, 'santa-');
  assert.equal(zcode.rulesRelPath, 'rules/AGENTS.md');
  assert.deepEqual(zcode.sessionEnvVars, ['ZCODE_SESSION_ID', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_SESSION_ID']);
  assert.equal(zcode.tools.shell, 'Bash');
  assert.equal(zcode.tools.read, 'Read');
  assert.equal(zcode.tools.write, 'Write');
  assert.equal(zcode.tools.edit, 'Edit');
  assert.equal(zcode.tools.search, 'Grep/Glob');
  assert.equal(zcode.tools.web, 'WebSearch/WebFetch');
  assert.equal(zcode.tools.subagent, 'Task');
  assert.deepEqual(zcode.blockedFanout, ['Agent', 'Task', 'Workflow']);
  assert.equal(zcode.launchInstruction, 'via the `Bash` tool');
  assert.equal(zcode.waitBackgroundInstruction, 'using the `Bash` tool with `run_in_background: true`');
  assert.equal(zcode.wakeupMechanism, 'ZCode detached background notification');
  assert.equal(zcode.missionControlUiHint, '`http://127.0.0.1:19898`');
});

test('boss policy JSON is the single canonical Smart Boss Mode policy', () => {
  const policy = ssot.loadBossPolicy();
  assert.deepEqual(
    policy.modes.project,
    ['role', 'directExecution', 'swarmCondition', 'procedure', 'verificationDiscipline', 'continuity', 'autonomy'],
  );
  // every declared placeholder is actually used by the canonical texts
  const allText = Object.values(policy.sections).join('\n') + Object.values(policy.paragraphs).join('\n');
  for (const key of ['plans_dir', 'santa_cli', 'shell_tool', 'wait_step', 'slash_run', 'blocked_fanout']) {
    assert.ok(allText.includes(`{${key}}`), `boss policy must use {${key}}`);
  }
  // verbatim guards (test_svc_chat.py depends on these exact phrases)
  assert.equal(policy.sections.autonomy, AUTONOMY_VERBATIM);
  assert.equal(policy.paragraphs.noProject, NO_PROJECT_VERBATIM);
  assert.ok(policy.paragraphs.freeSession.startsWith(FREE_SESSION_PREFIX));
  assert.ok(policy.sections.swarmCondition.includes('5+ file'));
  assert.ok(policy.sections.swarmCondition.includes('never ask or wait for {slash_run}'));
  assert.ok(policy.sections.swarmCondition.includes('Never use native fan-out ({blocked_fanout})'));
  assert.ok(policy.sections.procedure.includes('"type":"llm_worker"|"script_only"'));
  assert.ok(policy.sections.procedure.includes('{wait_step}'));
  assert.ok(policy.sections.procedure.includes('{verification}'));
  assert.ok(policy.sections.verificationDiscipline.includes('once per code revision'));
  assert.ok(policy.sections.verificationDiscipline.includes('relevant to the actual diff'));
  assert.ok(ssot.loadPrompts().verification.includes('never trust worker claims alone'));
  assert.ok(ssot.loadPrompts().workerVerification.includes('once per code revision'));
  assert.ok(policy.sections.continuity.includes('next unblocked step'));
  assert.ok(!policy.sections.continuity.includes('child boss'));
  assert.ok(!policy.sections.continuity.includes('Bounded delta review'));
  assert.ok(policy.sections.continuity.includes('cap at 2 review rounds maximum'));
  assert.ok(policy.sections.continuity.includes('in parallel when scopes do not contend'));
});

test('rendered goal command/skill requires parallel dispatch with isolated test resources', () => {
  for (const rel of ['mods/claude-mod/commands/goal.md', 'mods/antigravity-mod/skills/santa-goal/SKILL.md',
    'mods/codex-mod/skills/santa-goal/SKILL.md', 'mods/pi-mod/skills/santa-goal/SKILL.md', 'mods/zcode-mod/skills/santa-goal/SKILL.md']) {
    const text = fs.readFileSync(path.join(ROOT, rel), 'utf8');
    for (const s of ['### Parallel Execution & Resource Isolation', 'Prefer parallel dispatch', 'isolated per-task test resources',
      'post-task cleanup', 'Serialize only truly exclusive resources', '"depends_on":["M2a","M2b"]']) {
      assert.ok(text.includes(s), `${rel} missing ${s}`);
    }
  }
});

test('renderBossSystemPrompt fills every placeholder and rejects unknown ones', () => {
  const fx = fixture();
  const prompt = ssot.renderBossSystemPrompt('claude', { cwd: fx.projDemo, env: fx.env, santaCli: fx.santaCli });
  assert.doesNotMatch(prompt, /\{[a-z_]+\}/); // nothing left unfilled
  for (const snippet of [
    '(4) Post-task cleanup',
    'only task-created junk/temp files in',
    'YAGNI',
    path.dirname(ssot.plansDirFor({ cwd: fx.projDemo, env: fx.env })),
    'cap at 2 review rounds maximum',
    'unrestricted full execution authority',
  ]) {
    assert.ok(prompt.includes(snippet), `renderBossSystemPrompt missing ${snippet}`);
  }
  assert.throws(() => ssot.fillBraces('x {no_such_key} y', {}), /no_such_key/);
  assert.equal(ssot.fillBraces('a {{b}} c', {}), 'a {b} c');
});

// ---------------------------------------------------------------- bundles + --check

function expectedRels(harnessId) {
  const h = ssot.loadHarnesses().harnesses[harnessId];
  if (harnessId === 'claude') return [...COMMAND_IDS.map(c => `commands/${c}.md`), 'hooks/roleBandState.ts', 'santa.profile.json'];
  return [h.rulesRelPath, ...COMMAND_IDS.map((c) => path.join('skills', h.skillPrefix + c, 'SKILL.md')),
    ...(harnessId === 'agy' ? ['sidecars/mission_control/roleBandState.mjs'] : []), 'santa.profile.json'];
}

for (const harnessId of ['agy', 'codex', 'claude', 'pi', 'zcode']) {
  test(`renderHarnessBundle('${harnessId}') writes native bundle; --check passes and detects drift`, () => {
    const outDir = tmpdir(`bundle-${harnessId}`);
    const written = ssot.renderHarnessBundle(harnessId, outDir);
    const rels = expectedRels(harnessId);
    assert.equal(written.length, rels.length);
    for (const rel of rels) assert.ok(fs.existsSync(path.join(outDir, rel)), rel);

    // fresh render matches byte-for-byte, via module and CLI
    assert.deepEqual(ssot.checkHarnessBundle(harnessId, outDir), { ok: true, problems: [] });
    const cli = spawnSync('node', [RENDER_CJS, '--harness', harnessId, '--out', outDir, '--check'], { encoding: 'utf8' });
    assert.equal(cli.status, 0, cli.stderr);
    assert.match(cli.stdout, /byte-for-byte/);

    if (harnessId === 'agy') {
      fs.mkdirSync(path.join(outDir, 'hooks'));
      fs.writeFileSync(path.join(outDir, 'hooks', 'adapter.cjs'), 'runtime');
      assert.equal(ssot.checkHarnessBundle(harnessId, outDir).ok, true);
      fs.writeFileSync(path.join(outDir, 'hooks', 'stray.cjs'), 'unexpected');
      assert.ok(ssot.checkHarnessBundle(harnessId, outDir).problems.some((p) => p.kind === 'extra'));
      fs.unlinkSync(path.join(outDir, 'hooks', 'stray.cjs'));
      assert.ok(!fs.readFileSync(path.join(outDir, rels[0]), 'utf8').includes(path.resolve(ROOT)));
    }

    if (harnessId === 'zcode') {
      // every allowlisted zcode runtime file may coexist with the bundle...
      const runtimeFiles = [
        'README.md', 'package.json', '.zcode-plugin/plugin.json',
        '.claude-plugin/plugin.json', '.claude-plugin/marketplace.json',
        'assets/logo.svg', 'hooks/hooks.json', 'hooks/adapter.cjs',
        'scripts/install-plugin.sh', 'test/test_adapter.cjs',
      ];
      for (const rel of runtimeFiles) {
        const abs = path.join(outDir, rel);
        fs.mkdirSync(path.dirname(abs), { recursive: true });
        fs.writeFileSync(abs, 'runtime');
      }
      assert.deepEqual(ssot.checkHarnessBundle(harnessId, outDir), { ok: true, problems: [] });
      // ...but anything else in the plugin dir is drift
      fs.writeFileSync(path.join(outDir, '.zcode-plugin', 'stray.json'), 'unexpected');
      assert.ok(ssot.checkHarnessBundle(harnessId, outDir).problems.some((p) => p.kind === 'extra'));
      fs.unlinkSync(path.join(outDir, '.zcode-plugin', 'stray.json'));
    }

    // changed file -> mismatch with a readable diff hint
    const prefix = ssot.loadHarnesses().harnesses[harnessId].skillPrefix;
    const nativeRel = cmd => harnessId === 'claude' ? `commands/${cmd}.md` : path.join('skills', prefix + cmd, 'SKILL.md');
    const runRel = nativeRel('run');
    const diffRel = nativeRel('diff');
    if (['claude', 'agy'].includes(harnessId)) {
      const state = rels.at(-1);
      fs.appendFileSync(path.join(outDir, state), '// drift');
      assert.ok(ssot.checkHarnessBundle(harnessId, outDir).problems.some(p => p.rel === state && p.kind === 'mismatch'));
    }
    fs.appendFileSync(path.join(outDir, runRel), '\ndrift\n');
    let check = ssot.checkHarnessBundle(harnessId, outDir);
    assert.equal(check.ok, false);
    assert.ok(check.problems.some((p) => p.kind === 'mismatch' && p.rel === runRel), 'run skill drift reported');
    check = spawnSync('node', [RENDER_CJS, '--harness', harnessId, '--out', outDir, '--check'], { encoding: 'utf8' });
    assert.equal(check.status, 1);
    assert.match(check.stderr, /MISMATCH/);

    // missing and unexpected files are reported too (fresh bundles)
    const outDir2 = tmpdir(`bundle2-${harnessId}`);
    ssot.renderHarnessBundle(harnessId, outDir2);
    fs.unlinkSync(path.join(outDir2, diffRel));
    const extra = harnessId === 'claude' ? 'commands/EXTRA.md' : 'EXTRA.txt';
    fs.writeFileSync(path.join(outDir2, extra), 'stray');
    const problems = ssot.checkHarnessBundle(harnessId, outDir2).problems;
    assert.ok(problems.some((p) => p.kind === 'missing' && p.rel === diffRel), 'missing skill reported');
    assert.ok(problems.some((p) => p.kind === 'extra' && p.rel === extra));
    assert.equal(spawnSync('node', [RENDER_CJS, '--harness', harnessId, '--out', outDir2, '--check'], { encoding: 'utf8' }).status, 1);
  });
}

test('repository bundles match all five templates, including native Claude commands', () => {
  const cli = spawnSync(process.execPath, [RENDER_CJS, '--check'], { encoding: 'utf8' });
  assert.equal(cli.status, 0, cli.stderr);
  assert.equal(cli.stdout.match(/byte-for-byte/g).length, 5);
  assert.doesNotMatch(cli.stdout, /maki/);
  const purposes = ssot.PURPOSES;
  const tools = { diff: 'Bash(git diff:*), Bash(git status:*)', ui: 'Bash(open:*)' };
  const direct = {
    diff: ['git status --short | head -40', 'git diff HEAD --stat | tail -20', 'git diff HEAD -U1 | head -200'],
    ui: ['open http://127.0.0.1:19898 && echo opened'],
    msg: [],
  };
  const hints = {
    cancel: '<pipelineId> [--task <taskId>] --reason "<text>"',
    forget: '<mem_id> [mem_id...]',
    goal: "'<create|list|status|update|milestone|add-milestone|delete-milestone|link-pipeline|complete|reopen|block|pause|resume|cancel|delete|reassign|auto-continue|nudge> [args...]'",
    remember: "'[--important] [--kind fact|preference|decision] [--supersedes <mem_id>[,<mem_id>...]] <text>'",
    review: "'[approve|reject <kp_id> [reason]]'",
    rotate: "'[fast]'",
    run: '<spec.json> [--resume <pipelineId>] | --task "<prompt>" [--after <pipelineId>] [--mode fast|pinned] [--parallel N]',
    status: "'[--all]'",
  };
  for (const cmd of COMMAND_IDS) {
    const text = fs.readFileSync(path.join(ROOT, 'mods/claude-mod/commands', `${cmd}.md`), 'utf8');
    const [header, body] = text.split('\n---\n\n');
    assert.match(header, /^---\ndescription: \S+ .+\n/);
    assert.equal(header.split('\n').length, hints[cmd] ? 4 : 3, cmd);
    assert.equal(header.match(/^description: \S+ (.+)$/m)[1], purposes[cmd]);
    assert.equal(header.match(/^argument-hint: (.+)$/m)?.[1], hints[cmd], cmd);
    assert.equal(header.match(/^allowed-tools: (.+)$/m)[1], tools[cmd] || 'Bash(node:*)', cmd);
    assert.doesNotMatch(text, /\{\{|\/santa pool|^name:/m);
    const args = hints[cmd] || cmd === 'msg' ? ' $ARGUMENTS' : '';
    const invocation = `node "\${CLAUDE_PLUGIN_ROOT}/dist/index.js" ${cmd}${args}`;
    assert.deepEqual([...body.matchAll(/^!`(.+)`$/gm)].map(m => m[1]), direct[cmd] || [invocation], cmd);
    if (cmd === 'msg') assert.ok(body.includes('```sh\n' + invocation + '\n```'));
    if (['run', 'rotate'].includes(cmd)) assert.match(text, /\/santaclaude:pool/);
    if (cmd === 'run') {
      for (const marker of ['--after', '--resume', 'script_only', 'needs', 'exclusive', 'stream_event',
        '--include-partial-messages', 'run.output.delta', '<taskId>.summary.json']) assert.ok(body.includes(marker), marker);
    }
  }
});

test('all remember bundles reserve decision memories for explicit human input', () => {
  for (const [id, harness] of Object.entries(ssot.loadHarnesses().harnesses)) {
    if (harness.runtimeOnly) continue;
    const rel = id === 'claude' ? 'commands/remember.md' : `skills/${harness.skillPrefix}remember/SKILL.md`;
    const text = fs.readFileSync(path.join(ROOT, harness.repoDir, rel), 'utf8');
    assert.match(text, /`--kind decision` only for explicit human input or responses from the operator/, id);
    assert.match(text, /Never save `kind=decision` for coding work, implementation details, or decisions already reflected in code/, id);
  }
});

test('unknown harness ids are rejected by module and CLI', () => {
  assert.throws(() => ssot.renderHarnessBundle('trae', os.tmpdir()), /unknown harness/);
  assert.equal(spawnSync('node', [RENDER_CJS, '--harness', 'trae', '--out', os.tmpdir()], { encoding: 'utf8' }).status, 2);
});

// ---------------------------------------------------------------- per-harness content

test('rendered msg skills and native Claude command grant full owner Agent Mail authority', () => {
  const outputs = Object.keys(ssot.loadHarnesses().harnesses).map(harnessId => [
    `${harnessId} msg skill`, ssot.renderSkillMarkdown(harnessId, 'msg'),
  ]);
  const commandPath = 'mods/claude-mod/commands/msg.md';
  outputs.push([commandPath, fs.readFileSync(path.join(ROOT, commandPath), 'utf8')]);

  for (const [label, text] of outputs) {
    const plainText = text.replace(/\*\*/g, '');
    assert.match(plainText, /unrestricted execution authority across all connected SantaWork Network nodes/, label);
    assert.match(plainText, /No `SANTA_MAIL_TOKEN` is required/, label);
    assert.match(plainText, /--project host/, label);
    assert.doesNotMatch(plainText, /Never purge by mail/, label);
    assert.doesNotMatch(plainText, /requires direct human action/, label);
  }
});

test('agy run skill keeps the detached run_command protocol and auto-dispatch rules', () => {
  const run = ssot.renderSkillMarkdown('agy', 'run');
  for (const marker of [
    'name: santa-run',
    'WaitMsBeforeAsync: 500',
    'IsDaemon: false',
    'wait <pipelineId>',
    'Reactive Wakeup',
    'Swarm Condition',
    '## Swarm Condition (auto-dispatch)',
    'WITHOUT waiting for the owner to type `/santa-run`',
    'invoke_subagent',
    'run_command',
    '"type": "llm_worker"',
  ]) {
    assert.ok(run.includes(marker), `agy run skill missing: ${marker}`);
  }
  const ui = ssot.renderSkillMarkdown('agy', 'ui');
  assert.ok(ui.includes('sidecar://santaclaude/mission_control/'), 'agy ui skill must link the sidecar Mission Control');
  assert.ok(ssot.renderSkillMarkdown('agy', 'status').includes('`/santa-status`'));
  assert.ok(ssot.renderSkillMarkdown('agy', 'cancel').includes('`/santa-status`'));
});

test('codex skills use the codex tool vocabulary', () => {
  const run = ssot.renderSkillMarkdown('codex', 'run');
  for (const marker of ['name: santa-run', '$santa-run', 'spawn_agent', 'in a background shell session', 'background command completion']) {
    assert.ok(run.includes(marker), `codex run skill missing: ${marker}`);
  }
  const cancel = ssot.renderSkillMarkdown('codex', 'cancel');
  assert.ok(cancel.includes('`$santa-cancel`'));
  assert.ok(cancel.includes('shell'));
});

test('zcode skills use the zcode tool vocabulary', () => {
  const run = ssot.renderSkillMarkdown('zcode', 'run');
  for (const marker of [
    'name: santa-run',
    '/santa-run',
    'run_in_background: true',
    'wait <pipelineId>',
    'via the `Bash` tool',
    'ZCode detached background notification',
    'Swarm Condition',
  ]) {
    assert.ok(run.includes(marker), `zcode run skill missing: ${marker}`);
  }
  const msg = ssot.renderSkillMarkdown('zcode', 'msg');
  assert.match(msg, /adapters bridge `PI_SESSION_ID` and `ZCODE_SESSION_ID` to Claude session variables/);
  const ui = ssot.renderSkillMarkdown('zcode', 'ui');
  assert.ok(ui.includes('http://127.0.0.1:19898'));
  assert.ok(!ui.includes('sidecar://')); // sidecar pills are Antigravity-only
});

test('claude skills keep the Bash + run_in_background protocol', () => {
  const run = ssot.renderSkillMarkdown('claude', 'run');
  for (const marker of ['name: run', '/santaclaude:run', 'run_in_background: true', 'wait <pipelineId>', 'Swarm Condition']) {
    assert.ok(run.includes(marker), `claude run skill missing: ${marker}`);
  }
  const ui = ssot.renderSkillMarkdown('claude', 'ui');
  assert.ok(ui.includes('http://127.0.0.1:19898'));
  assert.ok(!ui.includes('sidecar://')); // sidecar pills are Antigravity-only
  const msg = ssot.renderSkillMarkdown('claude', 'msg');
  assert.ok(msg.includes('`CLAUDE_CODE_SESSION_ID`, then `CLAUDE_SESSION_ID`'));
});

test('no rendered skill keeps an unfilled placeholder (all 14 x 5 harnesses)', () => {
  for (const harnessId of ['claude', 'agy', 'codex', 'pi', 'zcode']) {
    for (const cmd of COMMAND_IDS) {
      const text = ssot.renderSkillMarkdown(harnessId, cmd);
      assert.doesNotMatch(text, /\{\{|\$ARGUMENTS|^!`|^allowed-tools:/m, `${harnessId}/${cmd}`);
      assert.ok(text.startsWith('---\n'), `${harnessId}/${cmd} keeps YAML frontmatter`);
      assert.match(text, new RegExp(`^name: ${ssot.loadHarnesses().harnesses[harnessId].skillPrefix}${cmd}$`, 'm'));
    }
  }
});

for (const harnessId of ['claude', 'agy', 'codex', 'pi', 'zcode']) {
  test(`${harnessId} rules file: no frontmatter, under 24 KB, carries policy + Mission Control`, () => {
    const h = ssot.loadHarnesses().harnesses[harnessId];
    const rules = ssot.renderRulesMarkdown(harnessId);
    assert.ok(!rules.startsWith('---'), 'rules must not have YAML frontmatter');
    assert.ok(Buffer.byteLength(rules, 'utf8') <= ssot.RULES_MAX_BYTES);
    assert.ok(rules.startsWith(`# SantaClaude — ${h.displayName} Rules`));
    assert.ok(rules.includes('## Smart Boss Mode'));
    assert.ok(rules.includes(ssot.loadBossPolicy().paragraphs.globalRules));
    assert.doesNotMatch(rules, /in this bound project|Auto-dispatch|Swarm flow|<project>-work|\[SantaClaude Smart Boss Mode\]/);
    assert.ok(rules.includes('## Mission Control'));
    assert.ok(rules.includes(h.missionControlUiHint));
    assert.doesNotMatch(rules, /Generated by|Do not edit this file by hand/);
    assert.doesNotMatch(rules, /## Slash commands|\| Command \| What it does \|/);
    assert.doesNotMatch(rules, /All commands run the SantaClaude CLI|Session identity is picked up from/);
  });
}

// ---------------------------------------------------------------- JS <-> Python parity

test('boss prompt parity: render-harness.cjs === boss_policy.py --render-prompt (all harnesses)', () => {
  const fx = fixture();
  for (const harnessId of ['claude', 'agy', 'codex', 'pi', 'zcode']) {
    const js = ssot.renderBossSystemPrompt(harnessId, { cwd: fx.projDemo, env: fx.env, santaCli: fx.santaCli });
    const py = renderPyPrompt({ harness: harnessId, cwd: fx.projDemo, santaCli: fx.santaCli }, fx.env);
    assert.equal(js, py, `prompt mismatch for ${harnessId}`);

    // the real CLI output carries every required routing element
    for (const marker of [
      '[SantaClaude Smart Boss Mode]',
      'spec JSON in',
      '"type":"llm_worker"|"script_only"',
      'use script_only for mechanical checks',
      `node "${fx.santaCli}" run <spec.json>`,
      'wait <pipelineId>',
      'never trust worker claims alone',
      'unrestricted full execution authority',
      'Auto-dispatch SantaClaude Swarm',
      'never ask or wait for',
      '5+ file',
    ]) {
      assert.ok(py.includes(marker), `${harnessId} prompt missing: ${marker}`);
    }
    const h = ssot.loadHarnesses().harnesses[harnessId];
    if (h.waitBackgroundInstruction) assert.ok(py.includes(h.waitBackgroundInstruction), `${harnessId} detached wait instruction`);
    assert.ok(py.includes(h.slashPrefix + 'run'), `${harnessId} slash run`);
    assert.ok(py.includes(path.join(fx.home, 'work', 'demoapp-work', 'plans')), 'plans dir follows the svc_chat rule');
  }
});

test('no-project and free-session paragraphs match svc_chat / hook behaviour in both renderers', () => {
  const fx = fixture();
  for (const harnessId of ['claude', 'agy']) {
    const base = ssot.renderBossSystemPrompt(harnessId, { cwd: fx.projDemo, env: fx.env, santaCli: fx.santaCli });
    assert.ok(!base.includes('not bound to a project'), 'base prompt must not carry the no-project paragraph');

    const js = ssot.renderBossSystemPrompt(harnessId, { cwd: fx.projDemo, env: fx.env, santaCli: fx.santaCli, noProject: true });
    const py = renderPyPrompt({ harness: harnessId, cwd: fx.projDemo, santaCli: fx.santaCli, noProject: true }, fx.env);
    assert.equal(js, py);
    assert.ok(js.includes('cd into it first'));
    assert.ok(js.includes('not bound to a project'));
    assert.ok(js.includes(NO_PROJECT_VERBATIM));
    assert.ok(js.includes(AUTONOMY_VERBATIM));
    assert.match(js, /reply in English/);
    assert.match(js, /Mission Control/);
    assert.doesNotMatch(js, /in this bound project|Write spec|Swarm flow|Auto-dispatch/);

    const jsFree = ssot.renderBossSystemPrompt(harnessId, { cwd: fx.outside, env: fx.env, santaCli: fx.santaCli, freeSession: true });
    const pyFree = renderPyPrompt({ harness: harnessId, cwd: fx.outside, santaCli: fx.santaCli, freeSession: true }, fx.env);
    assert.equal(jsFree, pyFree);
    assert.ok(jsFree.startsWith(FREE_SESSION_PREFIX));
    assert.ok(jsFree.includes('Smart Boss routing is off'));
    assert.ok(!jsFree.includes('[SantaClaude Smart Boss Mode]'));
    assert.throws(
      () => ssot.renderBossSystemPrompt(harnessId, { env: fx.env, noProject: true, freeSession: true }),
      /mutually exclusive/,
    );
    assert.equal(
      spawnSync('python3', [BOSS_PY, '--render-prompt', '--no-project', '--free-session', '--harness', harnessId], { env: fx.env, encoding: 'utf8' }).status,
      2,
      'python CLI rejects no-project + free-session together',
    );
  }
});

test('bypass: SANTA_SWARM=1 and boss-mode-off render an empty prompt in both renderers', () => {
  const fx = fixture();
  const swarmEnv = { ...fx.env, SANTA_SWARM: '1' };
  assert.equal(ssot.renderBossSystemPrompt('claude', { cwd: fx.projDemo, env: swarmEnv, santaCli: fx.santaCli }), '');
  assert.equal(renderPyPrompt({ harness: 'claude', cwd: fx.projDemo, santaCli: fx.santaCli }, swarmEnv), '');

  fs.mkdirSync(path.join(fx.home, '.santawork'), { recursive: true });
  fs.writeFileSync(path.join(fx.home, '.santawork', 'boss-mode-off'), '');
  assert.equal(ssot.bossBypassed({ env: fx.env }), true);
  assert.equal(ssot.renderBossSystemPrompt('agy', { cwd: fx.projDemo, env: fx.env, santaCli: fx.santaCli }), '');
  assert.equal(renderPyPrompt({ harness: 'agy', cwd: fx.projDemo, santaCli: fx.santaCli }, fx.env), '');
  assert.equal(runPy(['--session-kind', fx.projDemo], fx.env).stdout.trim(), 'project', 'escape hatch does not change session kind');
  const env = { ...fx.env, SANTAWORK_HOME: path.join(fx.home, 'isolated-state') };
  assert.equal(ssot.bossBypassed({ env }), false);
  assert.notEqual(renderPyPrompt({ harness: 'agy', cwd: fx.projDemo, santaCli: fx.santaCli }, env), '');
  fs.mkdirSync(env.SANTAWORK_HOME);
  fs.writeFileSync(path.join(env.SANTAWORK_HOME, 'boss-mode-off'), '');
  assert.equal(ssot.bossBypassed({ env }), true);
  assert.equal(renderPyPrompt({ harness: 'agy', cwd: fx.projDemo, santaCli: fx.santaCli }, env), '');
});

test('session kind and plans dir: python CLI matches the guard/svc_chat rules and the JS module', () => {
  const fx = fixture();
  // cwd under ~/projects/<X> -> project + <x>-work/plans; anything else -> free + misc
  assert.equal(runPy(['--session-kind', fx.projDemo], fx.env).stdout.trim(), 'project');
  assert.equal(runPy(['--session-kind', fx.outside], fx.env).stdout.trim(), 'free');
  assert.equal(runPy(['--print-plans-dir', fx.projDemo], fx.env).stdout.trim(), path.join(fx.home, 'work', 'demoapp-work', 'plans'));
  assert.equal(runPy(['--print-plans-dir', fx.outside], fx.env).stdout.trim(), path.join(fx.home, 'work', 'misc-work', 'plans'));
  assert.equal(ssot.sessionKind({ cwd: fx.projDemo, env: fx.env }), 'project');
  assert.equal(ssot.sessionKind({ cwd: fx.outside, env: fx.env }), 'free');
  assert.equal(String(ssot.plansDirFor({ cwd: fx.projDemo, env: fx.env })), path.join(fx.home, 'work', 'demoapp-work', 'plans'));
  assert.equal(String(ssot.plansDirFor({ cwd: fx.outside, env: fx.env })), path.join(fx.home, 'work', 'misc-work', 'plans'));

  // $SANTACLAUDE_PLANS_DIR wins over cwd (and marks the session project-bound)
  const override = path.join(fx.home, 'plans-override');
  const envOv = { ...fx.env, SANTACLAUDE_PLANS_DIR: override };
  assert.equal(runPy(['--print-plans-dir', fx.outside], envOv).stdout.trim(), override);
  assert.equal(runPy(['--session-kind', fx.outside], envOv).stdout.trim(), 'project');
  assert.equal(String(ssot.plansDirFor({ cwd: fx.outside, env: envOv })), override);
  assert.equal(ssot.sessionKind({ cwd: fx.outside, env: envOv }), 'project');

  // project name sanitisation mirrors svc_chat.py (DemoApp -> demoapp)
  const weird = path.join(fx.home, 'projects', 'My Great_App!');
  fs.mkdirSync(weird, { recursive: true });
  assert.equal(runPy(['--print-plans-dir', weird], fx.env).stdout.trim(), path.join(fx.home, 'work', 'my-great_app--work', 'plans'));

  // default santa_cli resolves to the repo build in both renderers
  const pyDefault = renderPyPrompt({ harness: 'claude', cwd: fx.projDemo }, fx.env);
  const jsDefault = ssot.renderBossSystemPrompt('claude', { cwd: fx.projDemo, env: fx.env });
  assert.equal(jsDefault, pyDefault);
  assert.ok(jsDefault.includes(path.join(ROOT, 'mods/claude-mod', 'dist', 'index.js')));
});

test('Maki is a runtime-only SDK profile', () => {
  const { maki, claude, pi } = ssot.loadHarnesses().harnesses;
  assert.equal(maki.runtimeOnly, true);
  assert.deepEqual(maki.tools, claude.tools);
  assert.equal(maki.slashPrefix, '/santa-');
  assert.equal(maki.skillPrefix, 'santa-');
  assert.deepEqual(maki.sessionEnvVars, ['CLAUDE_CODE_SESSION_ID', 'SANTA_SESSION_ID']);
  assert.deepEqual(maki.blockedFanout, ['Task', 'task', 'task_stop', 'task_message']);
  assert.deepEqual(pi.blockedFanout, ['subagent', 'Agent', 'Task', 'Workflow', 'spawn_agent']);
  assert.throws(() => ssot.renderHarnessBundle('maki', os.tmpdir()), /runtime-only/);
  const fx = fixture();
  fs.mkdirSync(path.join(fx.home, '.santawork'));
  fs.writeFileSync(path.join(fx.home, '.santawork', 'boss-mode-off'), '');
  assert.equal(ssot.renderBossSystemPrompt('maki', { env: fx.env }), '');
  assert.equal(renderPyPrompt({ harness: 'maki' }, fx.env), '');
});

test('physical links before parents and missing tails agree with Python without widening cleanup', () => {
  const { home, env, outside } = fixture();
  fs.symlinkSync(outside, path.join(home, 'alias'));
  fs.symlinkSync('alias/../missing', path.join(home, 'dangling'));
  fs.symlinkSync('storage', path.join(home, 'work'));
  for (const link of ['alias', 'dangling']) {
    const cwd = `${home}/${link}/../../projects/Demo/missing/../tail`;
    const opts = { harness: 'pi', cwd, env };
    assert.equal(ssot.sessionKind(opts), 'project');
    assert.equal(runPy(['--session-kind', cwd], env).stdout.trim(), 'project');
    const work = path.join(home, 'storage/demo-work');
    assert.equal(ssot.plansDirFor(opts), `${work}/plans`);
    assert.equal(runPy(['--print-plans-dir', cwd], env).stdout.trim(), `${work}/plans`);
    env.SANTACLAUDE_PLANS_DIR = `~/${link}/../shared/plans`;
    const ctx = ssot.resolveBossContext(opts);
    assert.equal(ctx.plansDir, `${home}/chat/shared/plans`);
    assert.equal(ctx.workDir, work);
    assert.ok(ctx.text.includes(`only task-created junk/temp files in ${work}.`));
    assert.equal(ctx.text, renderPyPrompt(opts, env));
    delete env.SANTACLAUDE_PLANS_DIR;
  }
  const cwd = `${home}/projects/DemoApp/escape/../ghost`;
  fs.symlinkSync(outside, path.join(home, 'projects/DemoApp/escape'));
  assert.equal(ssot.sessionKind({ cwd, env }), 'free');
  assert.equal(runPy(['--session-kind', cwd], env).stdout.trim(), 'free');
});

test('checker and unavailable watcher select safe dashboard policies before any turn ends', () => {
  const { env, projDemo } = fixture();
  const { verification, watcher } = ssot.loadPrompts();
  for (const harness of Object.keys(ssot.loadHarnesses().harnesses)) {
    const opts = { harness, channel: 'dashboard', watcherAvailable: false, cwd: projDemo, env };
    const ctx = ssot.resolveBossContext(opts);
    assert.match(ctx.text, /wait <pipelineId>.*foreground.*status/);
    assert.doesNotMatch(ctx.text, /END TURN|wakes|run_in_background/);
    assert.equal(ctx.text, renderPyPrompt(opts, env));
    assert.ok(ctx.text.includes(verification));
    assert.ok(ssot.renderSkillMarkdown(harness, 'run').includes(verification));
    const checker = { ...opts, role: 'checker', noProject: true, env: { ...env, SANTA_SWARM: '1' } };
    const check = ssot.resolveBossContext(checker);
    assert.equal(check.mode, 'checker');
    assert.match(check.text, /Read-only verification/);
    assert.ok(check.text.includes(ssot.fillBraces(watcher.checkerReply, { response_language: 'English' })));
    assert.doesNotMatch(check.text, /auto-dispatch|swarm|merge|push|node |shell|bash|wait <|CLI|END TURN/i);
    assert.equal(check.text, renderPyPrompt(checker, checker.env));
    assert.equal(check.text, renderPyPrompt({ harness, role: 'checker', channel: 'dashboard' }, env));
  }
  assert.throws(() => ssot.resolveBossContext({ role: 'unknown' }), /role/);
  assert.throws(() => ssot.resolveBossContext({ watcherAvailable: 'false' }), /boolean/);
});

test('boss context parity for every profile, mode and channel with external plans and relative CLI', () => {
  const fx = fixture();
  const env = { ...fx.env, SANTACLAUDE_PLANS_DIR: '~/custom/plans', SANTACLAUDE_CLI: path.relative(process.cwd(), RENDER_CJS), SANTA_DASHBOARD_CHAT: '1' };
  const contexts = [];
  const inputs = [];
  for (const harness of Object.keys(ssot.loadHarnesses().harnesses)) {
    for (const channel of ['cli', 'dashboard']) {
      for (const mode of ['project', 'free', 'no_project', 'bypass']) {
        const opts = { harness, channel, cwd: fx.projDemo, noProject: mode === 'no_project', freeSession: mode === 'free',
          env: { ...env, SANTA_SWARM: mode === 'bypass' ? '1' : '0' } };
        const ctx = ssot.resolveBossContext(opts);
        assert.equal(ctx.text, ssot.renderBossSystemPrompt(harness, opts));
        assert.equal(ctx.mode, mode);
        assert.equal(ctx.channel, channel);
        assert.equal(ctx.cli, fs.realpathSync(RENDER_CJS));
        if (mode === 'project') assert.equal(ctx.text.split(ctx.cli).length, 2);
        assert.equal(ctx.plansDir, path.join(fx.home, 'custom/plans'));
        assert.equal(ctx.workDir, path.join(fx.home, 'work/demoapp-work'));
        if (mode === 'bypass') assert.equal(ctx.text, '');
        if (mode === 'free') assert.equal(ctx.text, ssot.fillBraces(ssot.loadBossPolicy().paragraphs.freeSession, { response_language: 'English' }));
        if (mode === 'no_project') assert.ok(ctx.text.includes(NO_PROJECT_VERBATIM));
        if (mode !== 'project') assert.doesNotMatch(ctx.text, /Swarm flow|in this bound project|wait <pipelineId>/);
        else if (harness === 'maki' || channel === 'dashboard') {
          assert.match(ctx.text, /skip `wait <pipelineId>`.*END TURN immediately/);
          assert.ok(ctx.text.includes('[Pipeline <id> finished: <status>]'));
          assert.match(ctx.text, /idle for Agent Mail/);
          assert.doesNotMatch(ctx.text, /run_in_background|without ending your turn/);
        } else if (harness === 'pi') {
          assert.match(ctx.text, /via `bash`.*timeout.*without ending your turn/);
          assert.doesNotMatch(ctx.text, /END TURN|watcher|run_in_background/);
        } else {
          assert.match(ctx.text, /Immediately launch .*wait <pipelineId>.*report pipelineId in English, and END TURN/);
          assert.doesNotMatch(ctx.text, /skip `wait/);
        }
        contexts.push(ctx);
        inputs.push({ harness, channel, cwd: opts.cwd, no_project: opts.noProject, free_session: opts.freeSession,
          env: { HOME: fx.home, SANTA_SWARM: opts.env.SANTA_SWARM, SANTA_DASHBOARD_CHAT: '1',
            SANTACLAUDE_CLI: env.SANTACLAUDE_CLI, SANTACLAUDE_PLANS_DIR: env.SANTACLAUDE_PLANS_DIR } });
      }
    }
  }
  const py = spawnSync('python3', ['-c', `import json, sys
sys.path.insert(0, sys.argv[1])
from boss_policy import resolve_boss_context
print(json.dumps([resolve_boss_context(**x) for x in json.load(sys.stdin)]))`, path.dirname(BOSS_PY)], { input: JSON.stringify(inputs), encoding: 'utf8', env });
  assert.equal(py.status, 0, py.stderr);
  assert.deepEqual(JSON.parse(py.stdout), contexts);
  const opts = { harness: 'pi', cwd: fx.projDemo };
  assert.equal(ssot.resolveBossContext({ ...opts, env }).channel, 'dashboard');
  assert.equal(renderPyPrompt(opts, env), ssot.resolveBossContext({ ...opts, env }).text);
  assert.match(renderPyPrompt({ ...opts, channel: 'cli' }, env), /without ending your turn/);
  assert.throws(() => ssot.resolveBossContext({ channel: 'invalid' }), /channel/);
});

test('unbound roots stay free unless a nonblank override binds them; cleanup always uses canonical work', () => {
  const { home, outside, env } = fixture();
  for (const space of ['\u0085', '\uFEFF', '\u2007\u2028\t']) {
    for (const override of ['', '~/external/plans']) {
      env.SANTACLAUDE_PLANS_DIR = space + override + space;
      env.SANTACLAUDE_CLI = space + '~/custom/cli' + space;
      const ctx = ssot.resolveBossContext({ cwd: outside, env });
      assert.equal(ctx.mode, override ? 'project' : 'free');
      assert.equal(ctx.mode, runPy(['--session-kind', outside], env).stdout.trim());
      assert.equal(ctx.cli, home + '/custom/cli');
      assert.equal(ctx.workDir, home + '/work/misc-work');
      assert.equal(ctx.plansDir, override ? home + '/external/plans' : ctx.workDir + '/plans');
      assert.equal(ctx.text, renderPyPrompt({ harness: 'claude', cwd: outside }, env));
    }
  }
});

test('portable Pi docs separate channels; status distinguishes visibility from retention', () => {
  for (const text of ['run', 'status'].map(cmd => ssot.renderSkillMarkdown('pi', cmd))) {
    assert.match(text, /no watcher.*foreground.*SANTA_DASHBOARD_CHAT=1.*skip `wait.*END TURN immediately.*standalone CLI only.*without ending your turn/);
    assert.doesNotMatch(text, /Re-arm|Start `wait.*in the background/);
  }
  for (const id of Object.keys(ssot.loadHarnesses().harnesses)) {
    const text = id === 'claude' ? fs.readFileSync(path.join(ROOT, 'mods/claude-mod/commands/status.md'), 'utf8') : ssot.renderSkillMarkdown(id, 'status');
    assert.match(text, /2 h.*--all.*retained.*30 days.*configurable.*cannot recover/);
    assert.doesNotMatch(text, /24 h/);
  }
});

test('runtime prompt catalog renders standalone hints from capabilities', () => {
  const prompts = ssot.loadPrompts();
  assert.equal(prompts.attachmentFallback, 'Please analyze the attached file(s).');
  assert.equal(prompts.attachmentNoteHeader, 'Attached files (saved on disk, use the Read tool to open them):');
  assert.match(prompts.recovery, /Inspect existing pipelines.*git.*before continuing/);
  assert.match(ssot.fillBraces(prompts.codeIndexNote, { project: 'demo', cli: 'test code-index' }), /Code Index: demo.*\nCLI: test code-index/);
  for (const profile of Object.values(ssot.loadHarnesses().harnesses)) {
    const hint = ssot.fillBraces(prompts.mailToolHint, { display_name: profile.displayName, ...profile.tools });
    assert.ok(hint.includes(profile.tools.shell) && hint.includes(profile.tools.write));
  }
});

#!/usr/bin/env node
'use strict';
/*
 * SantaClaude SSOT harness renderer.
 *
 * Renders native commands (Claude) or rules + skills (other harnesses) from the Single
 * Source of Truth templates:
 *   templates/harnesses.json    harness profiles (tools, prefixes, instructions)
 *   templates/boss-policy.json  canonical Smart Boss Mode policy
 *   templates/skills/<cmd>.md.tmpl   native command and shared skill templates
 *   templates/roleBandState.mjs      standalone role band logic for Claude and Antigravity
 *
 * Module use:
 *   const r = require('./scripts/render-harness.cjs');
 *   r.renderHarnessBundle('agy', '/tmp/bundle');
 *
 * CLI use:
 *   node scripts/render-harness.cjs [--harness <id> [--out <dir>]] [--check]
 *
 * `--check` compares generated files byte-for-byte and rejects unexpected files,
 * except for the known runtime files that coexist with each harness's plugin bundle.
 */

const { createHash } = require('node:crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const TEMPLATES_DIR = path.join(ROOT, 'templates');
const SKILLS_DIR = path.join(TEMPLATES_DIR, 'skills');
const RULES_MAX_BYTES = 24 * 1024; // harnesses reject oversized rules files (AGENTS.md limits)
// Known runtime files that may coexist with a rendered bundle inside each harness's
// plugin directory: --check ignores these but still rejects anything else unexpected.
const RUNTIME_FILES_BY_HARNESS = {
  agy: new Set([
    'README.md', 'hooks.json', 'package.json', 'plugin.json', 'assets/logo.svg',
    'hooks/adapter.cjs', 'scripts/install-plugin.sh',
    'test/test_adapter.cjs', 'santawork.config.json',
    ...['app.js', 'index.html', 'main.mjs', 'package.json', 'sidecar.json', 'styles.css']
      .map((file) => `sidecars/mission_control/${file}`),
  ]),
  codex: new Set([
    'README.md', 'package.json', '.codex-plugin/plugin.json',
    '.claude-plugin/marketplace.json', '.agents/plugins/marketplace.json',
    'assets/logo.svg', 'assets/logo-small.svg', 'hooks/adapter.cjs',
    'hooks/hooks.template.json', 'scripts/install-plugin.sh', 'test/test_adapter.cjs',
    'santawork.config.json',
  ]),
  pi: new Set([
    'README.md', 'package.json', 'assets/logo.svg',
    'extensions/santaclaude/index.js',
    'scripts/install-plugin.sh', 'test/test_adapter.cjs', 'santawork.config.json',
  ]),
  zcode: new Set([
    'README.md', 'package.json', '.zcode-plugin/plugin.json',
    '.claude-plugin/plugin.json', '.claude-plugin/marketplace.json',
    'assets/logo.svg', 'hooks/hooks.json', 'hooks/adapter.cjs',
    'scripts/install-plugin.sh', 'test/test_adapter.cjs', 'santawork.config.json',
  ]),
};

const COMMANDS = fs.readdirSync(SKILLS_DIR).filter(file => /^[a-z]+\.md\.tmpl$/.test(file))
  .map(file => file.split('.')[0]).sort();

function actionTemplate(cmd) {
  if (!COMMANDS.includes(cmd)) {
    throw new Error(`unknown command "${cmd}" (known: ${COMMANDS.join(', ')})`);
  }
  const source = fs.readFileSync(path.join(SKILLS_DIR, `${cmd}.md.tmpl`), 'utf8');
  const [header, ...sections] = source.split(/^\{\{(command|skill|shared)\}\}\n/m);
  const description = header.match(/^---\ndescription: (.+)\n/)?.[1];
  if (!description || !header.endsWith('\n---\n\n') || !sections.includes('command') || !sections.includes('skill')) {
    throw new Error(`invalid action template: ${cmd}`);
  }
  const hint = header.match(/^argument-hint: (.+)$/m)?.[1];
  return { header, sections, description, hint: hint?.replace(/^'(.+)'$/, '$1') };
}

// Per-harness shell reference to the SantaClaude CLI build used inside skill docs.
// claude commands are packaged with the plugin (CLAUDE_PLUGIN_ROOT); every other
// harness resolves the checkout the same way the skills already do.
const CLI_PATH_BY_ID = {
  claude: '${CLAUDE_PLUGIN_ROOT}/dist/index.js',
  default: '${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js',
};

// ---------------------------------------------------------------- small helpers

function realpathSafe(p) {
  let real = path.isAbsolute(p) ? path.sep : process.cwd();
  const pending = p.split(path.sep).reverse();
  const links = new Map();
  while (pending.length) {
    const part = pending.pop();
    if (typeof part !== 'string') {
      links.set(part.link, real);
      continue;
    }
    if (!part || part === '.') continue;
    if (part === '..') {
      real = path.dirname(real);
      continue;
    }
    const next = path.join(real, part);
    if (links.has(next)) {
      real = links.get(next) || next;
      continue;
    }
    try {
      if (fs.lstatSync(next, { throwIfNoEntry: false })?.isSymbolicLink()) {
        const target = fs.readlinkSync(next);
        if (path.isAbsolute(target)) real = path.sep;
        links.set(next, null);
        pending.push({ link: next }, ...target.split(path.sep).reverse());
        continue;
      }
    } catch (err) {
      if (!err.syscall) throw err;
    }
    real = next;
  }
  return real;
}

function expandUser(p, home) {
  if (p === '~' || p.startsWith('~/')) return home + p.slice(1);
  return p;
}

function santaworkHome(env = process.env, home = defaultHome(env)) {
  return env.SANTAWORK_HOME || path.join(home, '.santawork');
}

function defaultHome(env) {
  return (env && env.HOME) || os.homedir();
}

/**
 * Python str.format subset shared with scripts/boss_policy.py: `{{`->`{`, `}}`->`}`,
 * `{name}` -> values[name]; unknown names throw so typos fail loudly.
 */
function fillBraces(text, values) {
  return text.replace(/\{\{|\}\}|\{([a-z_][a-z0-9_]*)\}/g, (m, key) => {
    if (m === '{{') return '{';
    if (m === '}}') return '}';
    if (!(key in values)) throw new Error(`boss policy placeholder {${key}} has no value`);
    return String(values[key]);
  });
}

/** Replace `{{KEY}}` template placeholders; unknown/missing keys throw. */
function fillMustache(text, values, source) {
  return text.replace(/\{\{([A-Z_]+)\}\}/g, (m, key) => {
    if (!(key in values)) {
      throw new Error(`template ${source || '?'} uses placeholder {{${key}}} with no value`);
    }
    return String(values[key]);
  });
}

function assertNoLeftoverMustache(text, source) {
  const left = text.match(/\{\{[^{}]*\}\}/);
  if (left) throw new Error(`template ${source || '?'} still has an unfilled placeholder: ${left[0]}`);
}

function readJson(file) {
  return JSON.parse(fs.readFileSync(file, 'utf8'));
}

// ---------------------------------------------------------------- loading

function loadHarnesses() {
  return readJson(path.join(TEMPLATES_DIR, 'harnesses.json'));
}

function loadPrompts() {
  return readJson(path.join(TEMPLATES_DIR, 'prompts.json'));
}

function loadBossPolicy() {
  return readJson(path.join(TEMPLATES_DIR, 'boss-policy.json'));
}

function harnessProfile(harnessId, loaded) {
  const data = loaded || loadHarnesses();
  const profile = data.harnesses && data.harnesses[harnessId];
  if (!Object.hasOwn(data.harnesses, harnessId)) {
    const known = Object.keys(data.harnesses || {}).sort().join(', ');
    throw new Error(`unknown harness "${harnessId}" (known: ${known})`);
  }
  return profile;
}

// ---------------------------------------------------------------- session rules
function trimOverride(value) {
  return String(value || '').replace(/^[\p{White_Space}\uFEFF]+|[\p{White_Space}\uFEFF]+$/gu, '');
}

function projectRoots({ home, env = process.env, config } = {}) {
  const h = home || defaultHome(env);
  if (!config) {
    try { config = JSON.parse(fs.readFileSync(path.join(santaworkHome(env, h), 'agent-bus', 'client.json'), 'utf8')); }
    catch { config = {}; }
  }
  const values = config?.projects_roots ?? config?.projects_root ?? config?.projects;
  const roots = new Set();
  const physicalHome = realpathSafe(h);
  for (const value of Array.isArray(values) ? values : [values]) {
    if (typeof value !== 'string' || !value.trim() || value.includes('\0')) continue;
    const expanded = expandUser(value, h);
    if (!path.isAbsolute(expanded)) continue;
    const root = realpathSafe(expanded);
    if (root !== path.sep && root !== physicalHome) roots.add(root);
  }
  return [...roots];
}

function sessionPaths({ cwd, env = process.env, home, projectsRoots } = {}) {
  const h = home || defaultHome(env);
  const real = realpathSafe(cwd || process.cwd());
  const projects = realpathSafe(`${h}/projects`);
  const roots = projectRoots({ home: h, env, config: projectsRoots && { projects_roots: projectsRoots } });
  const root = [...roots, projects].sort((a, b) => b.length - a.length)
    .find(dir => real === dir || real.startsWith(dir + path.sep));
  const relative = root && path.relative(root, real);
  const bound = !!relative || root === projects;
  const project = relative?.split(path.sep)[0] || 'misc';
  const name = project.toLowerCase().replace(/[^a-z0-9._-]/gu, '-');
  const external = relative && root !== projects;
  const workName = external ? `${name.slice(0, 100)}-${createHash('sha256')
    .update(path.join(root, project)).digest('hex').slice(0, 16)}` : name;
  const workDir = realpathSafe(`${h}/work/${workName}-work`);
  const override = trimOverride(env.SANTACLAUDE_PLANS_DIR);
  const plansDir = realpathSafe(override ? expandUser(override, h) : path.join(workDir, 'plans'));
  const physicalProject = bound ? path.join(root, relative ? project : '') : null;
  return { cwd: real, physicalProject, project: bound ? project : null, kind: bound || override ? 'project' : 'free', plansDir, workDir };
}

function plansDirFor(opts) {
  return sessionPaths(opts).plansDir;
}

function sessionKind(opts) {
  const { mode, kind } = resolveSession(opts);
  return mode === 'no_project' || mode === 'free' ? 'free' : kind;
}

function bossBypassed(opts) {
  const { env = process.env, home } = opts || {};
  const h = home || defaultHome(env);
  if (env.SANTA_SWARM === '1') return true; // headless worker inside a task worktree
  return fs.existsSync(path.join(santaworkHome(env, h), 'boss-mode-off')); // human escape hatch
}

// ---------------------------------------------------------------- boss prompt

const DEFAULT_RESPONSE_LANGUAGE = 'English';
// Checked-in skill docs must render identically on every host, so they name no language;
// the session policy (rendered per session) carries the configured one.
const SESSION_RESPONSE_LANGUAGE = "the session's response language";

/**
 * Language a session answers in: opts.responseLanguage > SANTAWORK_RESPONSE_LANGUAGE >
 * response_language in ~/.santawork/config.json or <repo>/config/santawork.json > English.
 * "Auto" (any case) follows the user's language.
 */
function responseLanguage(opts = {}) {
  const { env = process.env, home } = opts || {};
  let value = trimOverride(opts?.responseLanguage) || trimOverride(env.SANTAWORK_RESPONSE_LANGUAGE);
  for (const file of [path.join(santaworkHome(env, home || defaultHome(env)), 'config.json'), path.join(ROOT, 'config', 'santawork.json')]) {
    if (value) break;
    try {
      const raw = readJson(file)?.response_language;
      value = typeof raw === 'string' ? trimOverride(raw) : '';
    } catch { /* missing or malformed config: the next source decides */ }
  }
  if (!value) return DEFAULT_RESPONSE_LANGUAGE;
  return /^auto$/i.test(value) ? "the user's language" : value;
}

function defaultSantaCli(env = process.env) {
  const fromEnv = trimOverride(env.SANTACLAUDE_CLI);
  if (fromEnv) return realpathSafe(expandUser(fromEnv, defaultHome(env)));
  return realpathSafe(path.join(env.SANTAWORK_ROOT || env.SANTACLAUDE_ROOT || ROOT, 'mods', 'claude-mod', 'dist', 'index.js'));
}

function slashCommand(harness, cmd) {
  return harness.slashPrefix + cmd;
}

function slashExamples(harness, cmd) {
  const main = `\`${slashCommand(harness, cmd)}\``;
  if (harness.slashPrefix.endsWith('-')) {
    return `${main}, \`${harness.slashPrefix.slice(0, -1)} ${cmd}\``;
  }
  return main;
}

function blockedToolsFor(harnessId) {
  return harnessProfile(harnessId).blockedFanout;
}

function fanoutLabels(profile) {
  return profile.blockedFanout.map(tool => {
    const condition = profile.fanoutConditions?.[tool];
    return condition ? `${tool} (${condition})` : tool;
  });
}

function waitStep(profile, cli, channel, watcherAvailable = true, language = SESSION_RESPONSE_LANGUAGE) {
  const { waitSteps, waitReference, dashboardWait, portableWait } = loadHarnesses();
  const render = (strategy, ch) => fillBraces(waitSteps[strategy], {
    wait_command: cli ? `\`${cli} wait <pipelineId>\`` : waitReference,
    background: profile.waitBackgroundInstruction, watcher_context: profile.watcherContext?.[ch] || '',
    response_language: language,
  });
  if (channel === 'dashboard' || (!watcherAvailable && profile.waitStrategy?.cli === 'watcher')) {
    return render(dashboardWait[watcherAvailable ? 'available' : 'unavailable'], channel);
  }
  const standalone = render(profile.waitStrategy?.cli || 'background', 'cli');
  if (channel) return standalone;
  return fillBraces(portableWait, {
    fallback: render(dashboardWait.unavailable, 'dashboard'),
    dashboard: render(dashboardWait.available, 'dashboard'), cli: standalone,
  });
}

function templateVars(harness, harnessId, cmd) {
  const cli = `node "${CLI_PATH_BY_ID[harnessId] || CLI_PATH_BY_ID.default}"`;
  const vars = {
    DISPLAY_NAME: harness.displayName,
    SKILL_NAME: harness.skillPrefix + cmd,
    CMD: cmd,
    SLASH_CMD: slashCommand(harness, cmd),
    SLASH_EXAMPLES: slashExamples(harness, cmd),
    CLI_REF: cli,
    VERIFICATION: loadPrompts().verification,
    MAIL_REPLY_KINDS: loadPrompts().watcher.replyKinds.join('|'),
    BLOCKED_FANOUT: fanoutLabels(harness).map((t) => `\`${t}\``).join(', '),
    LAUNCH_INSTRUCTION: harness.launchInstruction,
    WAIT_STEP: ['run', 'status'].includes(cmd) ? (harness.runtimeOnly ? loadHarnesses().runtimeWait : waitStep(harness, cli)) : '',
    WAKEUP_MECHANISM: harness.wakeupMechanism,
    MISSION_CONTROL_HINT: harness.missionControlUiHint,
  };
  for (const [tool, name] of Object.entries(harness.tools)) {
    const key = tool.toUpperCase();
    vars[`${key}_TOOL`] = name; // SHELL_TOOL, READ_TOOL, WRITE_TOOL, ...
  }
  for (const other of COMMANDS) {
    vars[`SLASH_${other.toUpperCase()}`] = slashCommand(harness, other);
  }
  return vars;
}

function composePolicy(profile, { mode, channel, plansDir, workDir, cli, watcherAvailable, language }) {
  const policy = loadBossPolicy();
  const prompts = loadPrompts();
  const lang = language || responseLanguage();
  const values = {
    plans_dir: plansDir,
    work_dir: workDir,
    santa_cli: cli,
    verification: prompts.verification,
    checker_reply: fillBraces(prompts.watcher.checkerReply, { response_language: lang }),
    shell_tool: profile.tools.shell,
    wait_step: mode === 'project' ? waitStep(profile, null, channel, watcherAvailable, lang) : '',
    slash_run: slashCommand(profile, 'run'),
    blocked_fanout: fanoutLabels(profile).join(', '),
    mission_control: profile.missionControlUiHint,
    response_language: lang,
  };
  return policy.modes[mode].map(key => fillBraces(policy.sections[key] ?? policy.paragraphs[key], values)).join('\n\n');
}

function resolveSession(opts = {}) {
  const { env = process.env, freeSession, noProject, role = env.SANTA_ROLE === 'checker' ? 'checker' : 'boss', watcherAvailable = true } = opts;
  if (!['boss', 'checker'].includes(role)) throw new Error('role must be boss or checker');
  if (typeof watcherAvailable !== 'boolean') throw new Error('watcherAvailable must be boolean');
  if (noProject && freeSession) throw new Error('noProject and freeSession are mutually exclusive');
  const channel = opts.channel ?? (env.SANTA_DASHBOARD_CHAT === '1' ? 'dashboard' : 'cli');
  if (!['cli', 'dashboard'].includes(channel)) throw new Error('channel must be cli or dashboard');
  const paths = sessionPaths(opts);
  const unbound = noProject || (channel === 'dashboard' && env.SANTA_NO_PROJECT === '1');
  const mode = role === 'checker' ? 'checker' : bossBypassed(opts) ? 'bypass' : freeSession ? 'free' : unbound ? 'no_project' : paths.kind;
  return { ...paths, mode, channel };
}

function resolveBossContext(opts = {}) {
  const { harness = 'claude', env = process.env, watcherAvailable = true } = opts;
  const session = resolveSession(opts);
  const context = { ...session, cli: trimOverride(opts.santaCli) || defaultSantaCli(env) };
  const text = session.mode === 'bypass' ? ''
    : composePolicy(harnessProfile(harness), { ...context, watcherAvailable, language: responseLanguage(opts) });
  const contextHash = createHash('sha256').update(JSON.stringify([session.mode, session.physicalProject,
    session.plansDir, session.workDir, text])).digest('hex');
  return { ...context, text, contextHash };
}

function renderBossSystemPrompt(harness, opts) {
  return resolveBossContext({ ...opts, harness }).text;
}

function renderRulesMarkdown(harnessId, opts) {
  const harness = harnessProfile(harnessId);
  const body = opts?.cwd ? renderBossSystemPrompt(harnessId, opts) : loadBossPolicy().paragraphs.globalRules;
  const text = [
    `# SantaClaude — ${harness.displayName} Rules`,
    '',
    '## Smart Boss Mode',
    '',
    body,
    '',
    '## Mission Control',
    '',
    harness.missionControlUiHint,
    '',
  ].join('\n');
  assertNoLeftoverMustache(text, 'rules');
  const bytes = Buffer.byteLength(text, 'utf8');
  if (bytes > RULES_MAX_BYTES) {
    throw new Error(`rendered rules for ${harnessId} are ${bytes} bytes (limit ${RULES_MAX_BYTES})`);
  }
  return text;
}

function renderAction(harnessId, cmd, format) {
  const { header, sections, hint } = actionTemplate(cmd);
  const vars = templateVars(harnessProfile(harnessId), harnessId, cmd);
  if (hint) vars.ARGUMENT_HINT = hint;
  let template = format === 'command' ? header : '';
  for (let i = 0; i < sections.length; i += 2) {
    if (sections[i] === format || sections[i] === 'shared') template += sections[i + 1];
  }
  const text = fillMustache(template.trimEnd() + '\n', vars, `${cmd}.md.tmpl`);
  assertNoLeftoverMustache(text, `${cmd}.md.tmpl`);
  return text;
}

function renderSkillMarkdown(harnessId, cmd) {
  return renderAction(harnessId, cmd, 'skill');
}

// ---------------------------------------------------------------- bundles

function roleBandFile(typescript) {
  const template = fs.readFileSync(path.join(TEMPLATES_DIR, 'roleBandState.mjs'), 'utf8');
  // Inline /*: Type*/ annotations keep the canonical module executable as JS.
  const header = '// Generated by scripts/render-harness.cjs from templates/roleBandState.mjs.\n';
  return {
    rel: typescript ? 'hooks/roleBandState.ts' : 'sidecars/mission_control/roleBandState.mjs',
    text: header + (typescript ? "import type { Kid, Role } from '../types';\n\n" : '')
      + template.replace(/\/\*(:[^*]+)\*\//g, typescript ? '$1' : ''),
  };
}

/**
 * The runtime skill-root profile every harness plugin ships: hook adapters read it with
 * harnessRuntime.modSkillRoots instead of hardcoding their skill folders. Roots stay unexpanded
 * (leading ~, ${VAR} / ${VAR:-default}) so expansion follows the session's environment.
 */
function santaProfileFile(harnessId) {
  const runtime = harnessProfile(harnessId).runtime || {};
  const skillRoots = Array.isArray(runtime.skillRoots) ? runtime.skillRoots : [];
  return { rel: 'santa.profile.json', text: JSON.stringify({ harness: harnessId, skillRoots }, null, 2) + '\n' };
}

function bundleFiles(harnessId) {
  const harness = harnessProfile(harnessId);
  if (harness.runtimeOnly) throw new Error(`${harnessId} is runtime-only; no bundle`);
  if (harnessId === 'claude') {
    const commands = COMMANDS.map(cmd => ({
      rel: `commands/${cmd}.md`, text: renderAction(harnessId, cmd, 'command'),
    }));
    return [...commands, roleBandFile(true), santaProfileFile(harnessId)];
  }
  const files = [{ rel: harness.rulesRelPath, text: renderRulesMarkdown(harnessId) }];
  for (const cmd of COMMANDS) {
    files.push({ rel: path.join('skills', harness.skillPrefix + cmd, 'SKILL.md'), text: renderSkillMarkdown(harnessId, cmd) });
  }
  if (harnessId === 'agy') files.push(roleBandFile(false));
  files.push(santaProfileFile(harnessId));
  return files;
}

/** Materialize the native plugin bundle in outDir. Returns all generated paths. */
function renderHarnessBundle(harnessId, outDir, opts) {
  harnessProfile(harnessId); // validate before touching the filesystem
  const written = [];
  for (const file of bundleFiles(harnessId)) {
    const abs = path.join(outDir, file.rel);
    fs.mkdirSync(path.dirname(abs), { recursive: true });
    if (!fs.existsSync(abs) || !fs.readFileSync(abs).equals(Buffer.from(file.text))) {
      fs.writeFileSync(abs, file.text, 'utf8');
    }
    written.push(abs);
  }
  if (opts && opts.returnRelPaths) {
    return { written, rels: bundleFiles(harnessId).map((f) => f.rel) };
  }
  return written;
}

function walkFiles(dir, prefix) {
  const out = [];
  let entries;
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true });
  } catch (err) {
    if (err.code === 'ENOENT') return out;
    throw err;
  }
  for (const entry of entries.sort((a, b) => (a.name < b.name ? -1 : 1))) {
    const rel = prefix ? path.join(prefix, entry.name) : entry.name;
    if (entry.isDirectory()) out.push(...walkFiles(path.join(dir, entry.name), rel));
    else if (entry.isFile()) out.push(rel);
  }
  return out;
}

function firstDiff(a, b) {
  const n = Math.min(a.length, b.length);
  let i = 0;
  while (i < n && a[i] === b[i]) i += 1;
  return i;
}

function firstDiffLine(bufA, bufB, offset) {
  const upto = (buf, end) => buf.slice(0, Math.min(end + 1, buf.length)).toString('utf8').split('\n').length;
  return { renderedLine: upto(bufA, offset), onDiskLine: upto(bufB, offset) };
}

/**
 * Byte-for-byte comparison of outDir against a fresh render.
 * Returns { ok, problems: [{ rel, kind, detail }] }; ok is false when any expected
 * file is missing or differs, or when the directory contains unexpected extra files.
 */
function checkHarnessBundle(harnessId, outDir) {
  harnessProfile(harnessId);
  const problems = [];
  const expected = new Map(bundleFiles(harnessId).map((f) => [f.rel, Buffer.from(f.text, 'utf8')]));
  // Claude's plugin root is also a source/build tree; only commands/ and the
  // generated hook belong to the renderer. Don't traverse node_modules or dist.
  const actual = new Set(harnessId === 'claude'
    ? walkFiles(path.join(outDir, 'commands'), 'commands') : walkFiles(outDir, ''));
  if (harnessId === 'claude' && fs.existsSync(path.join(outDir, 'hooks/roleBandState.ts'))) {
    actual.add('hooks/roleBandState.ts');
  }
  // The bundle root of claude-mod also holds source/build trees, so the walk is limited to commands/;
  // generated root-level files are added here explicitly like the role band above.
  if (harnessId === 'claude' && fs.existsSync(path.join(outDir, 'santa.profile.json'))) {
    actual.add('santa.profile.json');
  }
  for (const [rel, rendered] of expected) {
    const abs = path.join(outDir, rel);
    if (!actual.has(rel)) {
      problems.push({ rel, kind: 'missing', detail: 'file is not in the bundle directory' });
      continue;
    }
    const onDisk = fs.readFileSync(abs);
    if (!onDisk.equals(rendered)) {
      const at = firstDiff(rendered, onDisk);
      const lines = firstDiffLine(rendered, onDisk, at);
      problems.push({
        rel,
        kind: 'mismatch',
        detail: `rendered ${rendered.length} bytes, on disk ${onDisk.length} bytes, first difference at byte ${at} `
          + `(rendered line ${lines.renderedLine}, on-disk line ${lines.onDiskLine})`,
      });
    }
  }
  const runtimeFiles = RUNTIME_FILES_BY_HARNESS[harnessId];
  for (const rel of actual) {
    if (!expected.has(rel) && !(runtimeFiles && runtimeFiles.has(rel.split(path.sep).join('/')))) {
      problems.push({ rel, kind: 'extra', detail: 'file in the directory is not part of the rendered bundle' });
    }
  }
  problems.sort((a, b) => (a.rel < b.rel ? -1 : a.rel > b.rel ? 1 : 0));
  return { ok: problems.length === 0, problems };
}

// ---------------------------------------------------------------- CLI

function parseArgs(argv) {
  const args = { harness: null, out: null, check: false };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if ((a === '--harness' || a === '--out') && (!argv[i + 1] || argv[i + 1].startsWith('--'))) {
      throw new Error(`${a} needs a value`);
    }
    if (a === '--harness') args.harness = argv[++i];
    else if (a === '--out') args.out = argv[++i];
    else if (a === '--check') args.check = true;
    else if (a === '--help' || a === '-h') args.help = true;
    else throw new Error(`unknown argument: ${a}`);
  }
  return args;
}

function main(argv) {
  if (argv[0] === '--bridge') {
    try {
      const opts = JSON.parse(fs.readFileSync(0, 'utf8'));
      const methods = {
        resolveSession, resolveBossContext, sessionKind, bossBypassed, projectRoots,
        resolvePath: ({ value, home }) => realpathSafe(expandUser(value, home)),
        makiSkills: () => Object.fromEntries(COMMANDS.map(id => [harnessProfile('maki').skillPrefix + id, renderSkillMarkdown('maki', id)])),
      };
      if (!Object.hasOwn(methods, argv[1])) throw new Error('unknown bridge method');
      process.stdout.write(JSON.stringify(methods[argv[1]](opts)));
      return 0;
    } catch (err) {
      console.error(err.message);
      return 2;
    }
  }
  let args;
  try {
    args = parseArgs(argv);
  } catch (err) {
    console.error(`error: ${err.message}`);
    console.error('usage: node scripts/render-harness.cjs [--harness <id> [--out <dir>]] [--check]');
    return 2;
  }
  if (args.help) {
    console.log('usage: node scripts/render-harness.cjs [--harness <id> [--out <dir>]] [--check]');
    console.log('  defaults to all checked-in bundles (repo only; no installation).');
    console.log('  --check exits 0 only when every file in <out> matches the render byte-for-byte.');
    return 0;
  }
  if (args.out && !args.harness) {
    console.error('error: --out requires --harness');
    return 2;
  }
  try {
    const profiles = loadHarnesses();
    let status = 0;
    for (const id of args.harness ? [args.harness] : Object.keys(profiles.harnesses)) {
      const profile = harnessProfile(id, profiles);
      if (profile.runtimeOnly) {
        if (args.harness) throw new Error(`${id} is runtime-only; no bundle`);
        continue;
      }
      const out = args.out || path.join(ROOT, profile.repoDir);
      if (args.check) {
        const { ok, problems } = checkHarnessBundle(id, out);
        if (ok) console.log(`ok: ${out} matches the rendered ${id} bundle byte-for-byte`);
        else status = 1;
        for (const p of problems) console.error(`MISMATCH ${id}/${p.rel}: ${p.kind} — ${p.detail}`);
      } else {
        console.log(`rendered ${renderHarnessBundle(id, out).length} files for ${id} into ${out}`);
      }
    }
    return status;
  } catch (err) {
    console.error(`error: ${err.message}`);
    return 2;
  }
}

if (require.main === module) {
  process.exitCode = main(process.argv.slice(2));
}

module.exports = {
  COMMANDS,
  get PURPOSES() {
    return Object.fromEntries(COMMANDS.map(cmd => [cmd, actionTemplate(cmd).description.replace(/^\S+ /, '')]));
  },
  RULES_MAX_BYTES,
  projectRoots,
  loadHarnesses,
  loadBossPolicy,
  loadPrompts,
  blockedToolsFor,
  resolveSession,
  resolveBossContext,
  responseLanguage,
  renderBossSystemPrompt,
  renderRulesMarkdown,
  renderSkillMarkdown,
  renderHarnessBundle,
  checkHarnessBundle,
  santaProfileFile,
  plansDirFor,
  sessionKind,
  bossBypassed,
  slashCommand,
  slashExamples,
  templateVars,
  fillBraces,
  realpathSafe,
  santaworkHome,
};

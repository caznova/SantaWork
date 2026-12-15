#!/usr/bin/env node
'use strict';
process.env.SANTA_HARNESS = 'zcode';
process.env.SANTA_MOD_NAME = 'zcode-mod';

// ZCode 0.17 provides Claude-compatible snake_case hook fields alongside its native fields.
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { spawn, spawnSync } = require('node:child_process');

const home = () => process.env.HOME || os.homedir();
const zcodeHome = () => process.env.ZCODE_HOME || path.join(home(), '.zcode');
const warn = err => console.error(`[SantaClaude ZCode] ${err.message || err}`);
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const safeId = /^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$/;

function resolveSantaPaths() {
  const checkout = path.resolve(__dirname, '../../..');
  let installed;
  try { installed = fs.readFileSync(path.join(zcodeHome(), 'santawork-root'), 'utf8').trim(); }
  catch (err) { if (err.code !== 'ENOENT') warn(err); }
  const defaultRoot = path.join(home(), 'projects/SantaWork');
  const santaRoot = process.env.SANTAWORK_ROOT || process.env.SANTACLAUDE_ROOT || [checkout, installed, defaultRoot]
    .find(root => root && ['scripts/render-harness.cjs', 'mods/claude-mod/dist/index.js', 'claude-mod/dist/index.js']
      .some(cli => fs.existsSync(path.join(root, cli)))) || defaultRoot;
  // Marketplace installs are copied outside the checkout. Bootstrap Core from the installer hint.
  const env = { ...process.env, SANTAWORK_ROOT: santaRoot };
  const current = path.join(santaRoot, 'mods', 'claude-mod');
  const legacy = path.join(santaRoot, 'claude-mod');
  const modRoot = env.SANTA_CLAUDE_MOD_ROOT || (fs.existsSync(current) || !fs.existsSync(legacy) ? current : legacy);
  const distDir = env.SANTA_CLAUDE_MOD_DIST || path.join(modRoot, 'dist');
  let runtime;
  try { runtime = require(path.join(distDir, 'harness/harnessRuntime.js')); }
  catch (err) { warn(`incompatible Core: ${err.message}`); }
  const policy = [checkout, santaRoot, installed, defaultRoot].filter(Boolean)
    .map(root => path.join(root, 'scripts/render-harness.cjs')).find(file => fs.existsSync(file));
  return { santaRoot, claudeModRoot: modRoot, dist: distDir, cli: path.join(distDir, 'index.js'), policy, runtime };
}

function computeHookIdentity(input, env = process.env, runtime = resolveSantaPaths().runtime) {
  const sessionId = String(input.session_id || input.sessionId || env.ZCODE_SESSION_ID ||
    env.CLAUDE_CODE_SESSION_ID || env.CLAUDE_SESSION_ID || '');
  const id = runtime.computeHookIdentity({ harness: 'zcode', rawSessionId: sessionId, env,
    subagentId: input.agent_id || input.agentId, subagentType: input.agent_type || input.agentType });
  return { ...id, sessionId, dashboardSession: id.sessionId };
}

function buildSkillSources(runtime = resolveSantaPaths().runtime) {
  // Registry roots from santa.profile.json (templates/harnesses.json runtime.skillRoots); older Core
  // runtimes without modSkillRoots fall back to the literal ZCode folders.
  const legacy = [path.join(zcodeHome(), 'skills'), path.join(zcodeHome(), 'cli/skills')];
  const roots = typeof runtime.modSkillRoots === 'function' ? runtime.modSkillRoots(__dirname, process.env) : legacy;
  return runtime.buildSkillSources(roots);
}

function hookOutput(hookEventName, values) {
  return { hookSpecificOutput: { hookEventName, ...values } };
}

const childEnv = (runtime, attest) => runtime.hookChildEnv?.(process.env, attest) ?? { HOME: home(), PATH: process.env.PATH };

function detached(command, args, env, payload) {
  const child = spawn(command, args, { env, detached: true, stdio: [payload ? 'pipe' : 'ignore', 'ignore', 'ignore'] });
  child.on('error', warn);
  if (payload) {
    child.stdin.on('error', warn);
    child.stdin.end(JSON.stringify(payload));
  }
  child.unref();
}

async function sessionStart({ paths, cwd, sessionId, role }) {
  const python = process.env.SANTA_PYTHON_BIN || 'python3';
  const canSpawn = process.env.SANTA_NO_SPAWN_DAEMONS !== '1';
  const { daemonEnv } = require(path.join(paths.dist, 'memory/memoryContext.js'));
  const up = await paths.runtime.queryDashboardJson('/api/status');
  if (!up && canSpawn) {
    detached(python, [process.env.SANTA_DASHBOARD_SCRIPT || path.join(paths.santaRoot, 'dashboard/server.py')], daemonEnv());
  }
  if (role === 'boss' && canSpawn) {
    detached(python, [process.env.SANTA_WATCHER_SCRIPT || path.join(paths.santaRoot, 'scripts/ensure-project-watcher.py'), '--path', cwd], daemonEnv());
  }
  const register = async () => {
    if (role !== 'boss') return null;
    const body = { harness: 'zcode', session_id: sessionId, title: null, renew: false };
    for (let attempt = 0; ; attempt++) {
      const result = await paths.runtime.queryDashboardJson('/api/session/register', body);
      if (result || up || !canSpawn || attempt === 3) return result;
      await delay(200);
    }
  };
  const sync = async () => {
    const { AutoSkillLearner } = require(path.join(paths.dist, 'skills/autoSkillLearner.js'));
    let timer;
    const expired = Symbol();
    try {
      const result = await Promise.race([new AutoSkillLearner().syncDiscoveredSkills(),
        new Promise(resolve => { timer = setTimeout(resolve, 1400, expired); })]);
      if (result !== expired) return result;
      detached(process.execPath, [paths.cli, 'skill-sync'], childEnv(paths.runtime));
    } catch (err) { warn(err); } finally { clearTimeout(timer); }
  };
  const [reg, synced] = await Promise.all([register(), sync()]);
  const lines = [];
  if (synced?.synced?.length || synced?.failed?.length || synced?.removed?.length) {
    lines.push(require(paths.cli).formatSyncResult(synced));
  }
  if (lines.length === 0) return {};
  return hookOutput('SessionStart', { additionalContext: lines.join('\n') });
}

// Never forward the raw prompt, tool inputs, or assistant response to the Agent Bus.
function spool(event, { sessionId, input, cwd, paths }) {
  if (process.env.SANTA_BUS === '0') return;
  const script = path.join(paths.claudeModRoot, 'hooks/hook-spool.sh');
  const record = { hook_event_name: event, session_id: sessionId, cwd };
  if (event !== 'UserPromptSubmit') record.transcript_path = input.transcript_path || input.transcriptPath || '';
  if (event === 'Stop') record.stop_reason = input.stop_reason || 'NO_TOOL_CALL';
  const result = spawnSync('/bin/sh', [script], { input: JSON.stringify(record), timeout: 2000,
    stdio: ['pipe', 'ignore', 'ignore'], env: { ...childEnv(paths.runtime), SANTA_HOOK_V: '2', SANTA_HOOK_EVENT: event } });
  if (result.error || result.status !== 0) warn(result.error || `hook-spool exited ${result.status}`);
}

async function promptSubmit(context) {
  const { paths, role, sessionId, input, cwd, session } = context;
  const prompt = String(input.prompt || '').trim();
  if (role === 'boss') {
    if (safeId.test(sessionId)) spool('UserPromptSubmit', context);
    if (prompt.startsWith('/')) {
      const { rememberFromPrompt, textSha } = require(path.join(paths.dist, 'memory/attest.js'));
      const typed = rememberFromPrompt(prompt);
      if (typed) {
        const { SantaServicesBridge } = require(path.join(paths.dist, 'services/bridgeClient.js'));
        await new SantaServicesBridge().attest({ kind: 'human_typed', actor_kind: 'boss_human',
          text_sha: textSha(typed.text), session_id: sessionId.slice(0, 100) }, 900);
      }
    }
  }
  const skipFirst = !prompt || prompt.startsWith('/');
  const safeSid = sessionId.replace(/[^a-z0-9_-]/gi, '_').slice(0, 128);
  return paths.runtime.firstTurnHook('zcode', sessionId, async (firstTurn, mailContext, policy) => {
    const lines = mailContext ? [mailContext] : [];
    if (firstTurn && role === 'boss') {
      require(path.join(paths.dist, 'hooks/sessionTitle.js')).rememberFirstPrompt(sessionId, prompt);
    }
    if (!skipFirst && (firstTurn || !policy)) {
      const { SantaClaudeMod } = require(paths.cli);
      const ctx = await new SantaClaudeMod().buildPromptContext(prompt, { firstTurn, sessionId: safeSid, harness: 'zcode', cwd });
      if (ctx?.text) lines.push(ctx.text);
    }
    if (policy) {
      if (session.mode === 'project') fs.mkdirSync(session.plansDir, { recursive: true });
      lines.push(policy);
    }
    return lines.length ? hookOutput('UserPromptSubmit', { additionalContext: lines.join('\n\n') }) : {};
  }, require.main === module, { skipFirst, session: role === 'boss' ? session : undefined, mail: !skipFirst && role === 'boss' && safeId.test(sessionId) ? context.mail : undefined }).catch(err => {
    warn(err);
    return {};
  });
}

function rewriteCommand(cmd, sid, runtime = resolveSantaPaths().runtime) {
  const updated = runtime.injectSessionIntoSantaCommand(cmd, sid);
  return updated && updated.replace(`CLAUDE_CODE_SESSION_ID=${sid} `, `SANTA_HARNESS=zcode CLAUDE_CODE_SESSION_ID=${sid} `);
}

function toolEvent(event, { paths, role, input, sessionId, dashboardSession, agentId, cwd }) {
  const pre = event === 'PreToolUse';
  const name = input.tool_name || input.toolName || 'unknown';
  const args = input.tool_input || input.toolInput || {};
  const output = input.tool_response ?? input.toolResponse ?? '';
  const command = pre && name === 'Bash' && rewriteCommand(args.command, sessionId, paths.runtime);
  const effective = command ? { ...args, command } : args;
  const body = paths.runtime.buildRedactedEventPayload({ harness: 'zcode', eventType: event, cwd,
    sessionId: dashboardSession, agentId, role, model: input.model || input.modelName, toolName: name,
    toolInput: effective, toolOutput: pre ? '' : output, status: pre ? undefined : input.error ? 'error' : 'completed' });
  let attestation;
  if (!pre && name === 'Bash') {
    try {
      const { attestationForToolCall } = require(path.join(paths.dist, 'memory/attest.js'));
      attestation = attestationForToolCall({ ...input, tool_name: name, tool_input: args, tool_response: output }, role, agentId, dashboardSession);
    } catch (err) { warn(err); }
  }
  detached(process.execPath, [__filename, '--publish'], childEnv(paths.runtime, !!attestation), { body, attestation });
  // Do not return permissionDecision: 'allow'; let ZCode apply its normal permissions.
  return command ? hookOutput(event, { updatedInput: effective }) : {};
}

async function dispatchHook(event, input) {
  const paths = resolveSantaPaths();
  const policy = require(paths.policy);
  const rawCwd = input.cwd || process.env.ZCODE_PROJECT_DIR;
  const session = event === 'UserPromptSubmit'
    ? policy.resolveBossContext({ harness: 'zcode', cwd: rawCwd, santaCli: paths.cli })
    : policy.resolveSession({ cwd: rawCwd });
  const name = input.tool_name || input.toolName;
  if (event === 'PreToolUse' && !input.agent_id && !input.agentId && session.mode === 'project' &&
      policy.blockedToolsFor('zcode').includes(name === 'DynamicWorkflow' ? 'Workflow' : name)) {
    return hookOutput(event, {
      permissionDecision: 'deny', permissionDecisionReason: `[SantaClaude Smart Boss Mode] ${name} is blocked for native fan-out. Write the plan in ${session.plansDir} and submit it with ${paths.cli}.`,
    });
  }
  const mail = paths.runtime?.HOOK_POLICY_CONTRACT_VERSION === 2 && paths.runtime.promptCapabilities?.(paths.runtime);
  if (!mail) {
    console.error('SantaClaude: incompatible Core; rebuild claude-mod for fenced first-turn and mail claims');
    return {};
  }
  const id = computeHookIdentity(input, process.env, paths.runtime);
  process.env.CLAUDE_CODE_SESSION_ID = process.env.CLAUDE_SESSION_ID = id.sessionId;
  process.env.SANTACLAUDE_SKILL_SOURCES = buildSkillSources(paths.runtime);
  const { cwd } = session;
  if (event !== 'PreToolUse' && event !== 'PostToolUse') {
    try { process.chdir(cwd); } catch (err) { warn(err); }
  }
  const ctx = { ...id, input, paths, session, cwd, mail };
  switch (event) {
    case 'SessionStart': return sessionStart(ctx);
    case 'UserPromptSubmit': return promptSubmit(ctx);
    case 'PreToolUse': case 'PostToolUse': return toolEvent(event, ctx);
    case 'Stop':
      detached(process.execPath, [paths.cli, 'skill-sync'], childEnv(paths.runtime));
      spool(event, ctx);
      return {};
    case 'SessionEnd': case 'SubagentStop':
      if (event === 'SessionEnd') spool(event, ctx);
      await paths.runtime.postAgentEnd(id.dashboardSession, id.agentId, input.reason || event);
      return {};
    default: return {};
  }
}

async function main(event) {
  console.log = console.error; // Reserve stdout for ZCode even during Core's first-run bootstrap.
  const input = JSON.parse(fs.readFileSync(0, 'utf8') || '{}');
  if (event === '--publish') {
    const tasks = [resolveSantaPaths().runtime.postDashboardJson('/api/events', input.body)];
    if (input.attestation) {
      const { SantaServicesBridge } = require(path.join(resolveSantaPaths().dist, 'services/bridgeClient.js'));
      tasks.push(new SantaServicesBridge().attest(input.attestation, 1500));
    }
    await Promise.all(tasks);
  } else {
    const result = await dispatchHook(event, input);
    if (result === undefined) return;
    await new Promise(resolve => process.stdout.write(`${JSON.stringify(result)}\n`, resolve));
  }
}

if (require.main === module) main(process.argv[2]).then(() => process.exit(0), err => {
  warn(err);
  if (process.argv[2] !== '--publish') process.stdout.write('{}\n', () => process.exit(0));
  else process.exit(1);
});
module.exports = { computeHookIdentity, resolveSantaPaths, buildSkillSources, dispatchHook, rewriteCommand };

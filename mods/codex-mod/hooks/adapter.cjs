#!/usr/bin/env node
'use strict';
process.env.SANTA_HARNESS = 'codex';
process.env.SANTA_MOD_NAME = 'codex-mod';

// Codex owns permissions and AGENTS.md; Core owns enrichment, memory and delivery.
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { spawn, spawnSync } = require('node:child_process');
const { resolveBossContext, resolveSession, blockedToolsFor, santaworkHome } = require('../../../scripts/render-harness.cjs');
const resolveModRoot = require('../../../scripts/claude-mod-root.cjs');

const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$/;
const SHELL = new Set(['Bash', 'shell', 'exec_command', 'local_shell']);
const FANOUT = new Set(blockedToolsFor('codex'));
const checkout = path.resolve(__dirname, '../../..');
const modRoot = resolveModRoot(process.env.SANTAWORK_ROOT || process.env.SANTACLAUDE_ROOT || checkout);
const dist = path.resolve(process.env.SANTA_CLAUDE_MOD_DIST || path.join(modRoot, 'dist'));
let runtime;
try { runtime = require(path.join(dist, 'harness/harnessRuntime.js')); }
catch (err) { console.error(`SantaClaude: incompatible Core: ${err.message}`); }
const childEnv = attest => runtime.hookChildEnv?.(process.env, attest) ?? { HOME: process.env.HOME, PATH: process.env.PATH };
const home = () => process.env.HOME || os.homedir();
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

function resolveSantaPaths(env = process.env) {
  return runtime.resolveSantaPaths({ adapterDir: __dirname, env });
}

function buildSkillSources(env = process.env) {
  // Registry roots from santa.profile.json (templates/harnesses.json runtime.skillRoots, including
  // the ${CODEX_HOME:-~/.codex} expansion); older Core runtimes fall back to the literal folder.
  const legacy = [path.join(env.CODEX_HOME || path.join(env.HOME || os.homedir(), '.codex'), 'skills')];
  const roots = typeof runtime.modSkillRoots === 'function' ? runtime.modSkillRoots(__dirname, env) : legacy;
  return runtime.buildSkillSources(roots, env);
}

function threadId(input, env = process.env) {
  return String(input.session_id || input.thread_id || input.conversation_id || env.CODEX_THREAD_ID ||
    env.CODEX_SESSION_ID || env.CLAUDE_SESSION_ID || '');
}

function computeHookIdentity(input, env = process.env) {
  return runtime.computeHookIdentity({ harness: 'codex', rawSessionId: threadId(input, env), env,
    subagentId: input.agent_id || env.CODEX_SUBAGENT_ID, subagentType: input.agent_type || env.CODEX_SUBAGENT_TYPE });
}

function detached(cmd, args, env, stdin) {
  const child = spawn(cmd, args, { env, detached: true, stdio: [stdin === undefined ? 'ignore' : 'pipe', 'ignore', 'ignore'] });
  child.on('error', err => console.error(`SantaClaude: could not launch ${path.basename(cmd)}: ${err.message}`));
  if (stdin !== undefined) {
    child.stdin.on('error', err => console.error(`SantaClaude background job: ${err.message}`));
    child.stdin.end(stdin);
  }
  child.unref();
}

async function within(promise, ms, fallback) {
  let timer;
  try {
    return await Promise.race([promise, new Promise(resolve => { timer = setTimeout(() => resolve(fallback), ms); })]);
  } finally { clearTimeout(timer); }
}

function syncLater(dist) {
  detached(process.execPath, [path.join(dist, 'index.js'), 'skill-sync'], {
    ...childEnv(), SANTACLAUDE_SKILL_SOURCES: buildSkillSources(),
  });
}

function context(hookEventName, additionalContext) {
  return additionalContext ? { hookSpecificOutput: { hookEventName, additionalContext } } : {};
}

async function sessionStart(ctx) {
  const { santaRoot, claudeModDist, cwd, boss, thread } = ctx;
  process.env.SANTACLAUDE_SKILL_SOURCES = buildSkillSources();
  const { daemonEnv } = require(path.join(claudeModDist, 'memory/memoryContext.js'));
  const { AutoSkillLearner } = require(path.join(claudeModDist, 'skills/autoSkillLearner.js'));
  const { formatSyncResult } = require(path.join(claudeModDist, 'index.js'));
  const python = process.env.SANTA_PYTHON_BIN || 'python3';
  const cold = !await runtime.queryDashboardJson('/api/status', undefined, { timeoutMs: 700 });
  if (process.env.SANTA_NO_SPAWN_DAEMONS !== '1') {
    if (cold) detached(python, [process.env.SANTA_DASHBOARD_SCRIPT || path.join(santaRoot, 'dashboard/server.py')], daemonEnv());
    if (boss) detached(python, [process.env.SANTA_WATCHER_SCRIPT || path.join(santaRoot, 'scripts/ensure-project-watcher.py'), '--path', cwd], daemonEnv());
  }
  async function register() {
    if (!boss) return null;
    const body = { harness: 'codex', session_id: thread, title: null, renew: false };
    // A newly spawned Python dashboard may not yet be listening.
    for (const wait of cold ? [200, 250, 400] : [0]) {
      if (wait) await delay(wait);
      const reg = await runtime.queryDashboardJson('/api/session/register', body);
      if (reg) return reg;
    }
    return null;
  }
  const expired = Symbol('sync timeout');
  const [sync, reg] = await Promise.all([
    within(new AutoSkillLearner().syncDiscoveredSkills().catch(() => null), 1400, expired), register(),
  ]);
  const lines = [];
  if (sync === expired) syncLater(claudeModDist);
  else if (sync?.synced?.length || sync?.failed?.length || sync?.removed?.length) lines.push(formatSyncResult(sync));
  return context('SessionStart', lines.join('\n'));
}

function spoolPrompt(thread) {
  const bus = path.join(santaworkHome(), 'agent-bus');
  try {
    if (JSON.parse(fs.readFileSync(path.join(bus, 'client.json'), 'utf8')).enabled === true) {
      const record = { hook_event_name: 'UserPromptSubmit', session_id: thread, santa: { v: 2, ts: Date.now(), ppid: process.ppid } };
      fs.appendFileSync(path.join(bus, 'spool.jsonl'), JSON.stringify(record) + '\n', { mode: 0o600 });
    }
  } catch (err) { if (err.code !== 'ENOENT') console.error(`SantaClaude prompt spool: ${err.message}`); }
}

async function promptSubmit(input, { claudeModDist, cwd, thread, boss, session, mail }) {
  const prompt = String(input.prompt || '').trim();
  const bus = boss && process.env.SANTA_BUS !== '0' && SAFE_ID.test(thread);
  if (bus) spoolPrompt(thread);
  const skipFirst = !prompt || prompt.startsWith('/') || prompt.startsWith('$santa-');
  if (skipFirst) {
    if (boss) {
      const { rememberFromPrompt, textSha } = require(path.join(claudeModDist, 'memory/attest.js'));
      const typed = rememberFromPrompt(prompt);
      if (typed) {
        const { SantaServicesBridge } = require(path.join(claudeModDist, 'services/bridgeClient.js'));
        await new SantaServicesBridge().attest({ kind: 'human_typed', actor_kind: 'boss_human',
          text_sha: textSha(typed.text), session_id: thread.slice(0, 100) }, 900);
      }
    }
  }
  const safeSid = thread.replace(/[^a-z0-9_-]/gi, '_').slice(0, 128);
  return runtime.firstTurnHook('codex', thread, async (firstTurn, mailContext, policy) => {
    const parts = mailContext ? [mailContext] : [];
    if (policy) {
      if (session.mode === 'project') fs.mkdirSync(session.plansDir, { recursive: true });
      parts.push(policy);
      if (!firstTurn) return context('UserPromptSubmit', parts.join('\n\n'));
    }
    if (skipFirst) return context('UserPromptSubmit', mailContext);
    const { SantaClaudeMod } = require(path.join(claudeModDist, 'index.js'));
    const result = await new SantaClaudeMod().buildPromptContext(prompt, { firstTurn, sessionId: safeSid, harness: 'codex', cwd });
    if (result?.text) parts.push(result.text);
    return context('UserPromptSubmit', parts.join('\n\n'));
  }, require.main === module, { mail: bus ? mail : undefined, skipFirst, session: boss ? session : undefined }).catch(err => {
    console.error(`SantaClaude prompt enrichment: ${err.message}`);
    return {};
  });
}

// exec_command uses cmd; shell accepts a command string or an argv vector.
function commandOf(args) {
  if (typeof args.cmd === 'string') return args.cmd;
  if (typeof args.command === 'string') return args.command;
  if (Array.isArray(args.command)) return args.command.join(' ');
  return '';
}

const injectSessionIdIntoCommand = runtime?.injectSessionIntoSantaCommand;

function updatedShellArgs(args, sid) {
  if (!runtime.SAFE_SESSION_RE.test(sid)) return null;
  if (Array.isArray(args.command)) {
    const argv = args.command;
    if (/^(?:ba|z|da)?sh$/.test(path.basename(String(argv[0]))) && /^-[a-z]*c$/.test(argv[1]) && typeof argv[2] === 'string') {
      const updated = injectSessionIdIntoCommand(argv[2], sid);
      return updated ? { ...args, command: [argv[0], argv[1], updated, ...argv.slice(3)] } : null;
    }
    if (path.basename(String(argv[0])) === 'node' && /(?:^|\/)claude-mod\/dist\/index\.js$/.test(argv[1])) {
      return { ...args, command: ['env', `CLAUDE_CODE_SESSION_ID=${sid}`, ...argv] };
    }
    return null;
  }
  const updated = injectSessionIdIntoCommand(commandOf(args), sid);
  return updated ? { ...args, [typeof args.cmd === 'string' ? 'cmd' : 'command']: updated } : null;
}

function toolUse(event, input, ctx) {
  const { claudeModDist, cwd, identity, thread } = ctx;
  const { sessionId, agentId, role } = identity;
  const pre = event === 'PreToolUse';
  const name = String(input.tool_name || 'unknown');
  const args = input.tool_input || {};
  const updatedInput = pre && SHELL.has(name) ? updatedShellArgs(args, thread) : null;
  const output = input.tool_response ?? '';
  const eventBody = runtime.buildRedactedEventPayload({ harness: 'codex', eventType: event, cwd,
    sessionId, agentId, role, model: input.model, toolName: name, toolInput: updatedInput || args,
    toolOutput: pre ? '' : output, status: pre ? undefined : input.error ? 'error' : 'completed' });
  let attestation;
  if (!pre && SHELL.has(name)) {
    const { attestationForToolCall } = require(path.join(claudeModDist, 'memory/attest.js'));
    attestation = attestationForToolCall({ tool_name: 'shell', tool_input: { command: commandOf(args) },
      tool_response: output, agent_type: input.agent_type }, role, agentId, sessionId);
  }
  detached(process.execPath, [__filename, '--publish'], childEnv(!!attestation), JSON.stringify({ eventBody, claudeModDist, attestation }));
  // Never short-circuit Codex's own approval policy on ordinary tool calls.
  return updatedInput ? { hookSpecificOutput: { hookEventName: event, updatedInput } } : {};
}

async function publish({ eventBody, attestation, claudeModDist }) {
  const requests = [runtime.postDashboardJson('/api/events', eventBody)];
  if (attestation) {
    const { SantaServicesBridge } = require(path.join(claudeModDist, 'services/bridgeClient.js'));
    requests.push(new SantaServicesBridge().attest(attestation, 1500));
  }
  await Promise.all(requests);
}

function stop(input, { claudeModRoot, claudeModDist, cwd, thread }) {
  syncLater(claudeModDist);
  spawnSync('/bin/sh', [path.join(claudeModRoot, 'hooks/hook-spool.sh')], {
    input: JSON.stringify({ hook_event_name: 'Stop', session_id: thread, transcript_path: input.transcript_path || '',
      cwd, stop_reason: input.stop_reason || 'NO_TOOL_CALL' }), timeout: 2000,
    env: { ...childEnv(), SANTA_HOOK_V: '2', SANTA_HOOK_EVENT: 'Stop' }, stdio: ['pipe', 'ignore', 'ignore'],
  });
  return {};
}

async function dispatchHook(event, input) {
  const session = event === 'UserPromptSubmit'
    ? resolveBossContext({ harness: 'codex', cwd: input.cwd, santaCli: path.join(dist, 'index.js') })
    : resolveSession({ cwd: input.cwd });
  const name = input.tool_name;
  if (event === 'PreToolUse' && FANOUT.has(name) && !input.agent_id && !process.env.CODEX_SUBAGENT_ID && session.mode === 'project') {
    return { hookSpecificOutput: { hookEventName: event, permissionDecision: 'deny',
      permissionDecisionReason: `[SantaClaude Smart Boss Mode] ${name} is blocked for native fan-out. Submit a SantaClaude DAG plan from ${session.plansDir}.` } };
  }
  const mail = runtime?.HOOK_POLICY_CONTRACT_VERSION === 2 && runtime.promptCapabilities?.(runtime);
  if (!mail) {
    console.error('SantaClaude: incompatible Core; rebuild claude-mod for fenced first-turn and mail claims');
    return {};
  }
  const thread = threadId(input);
  process.env.CODEX_THREAD_ID = thread;
  const identity = computeHookIdentity(input);
  const { cwd } = session;
  if (event !== 'PreToolUse' && event !== 'PostToolUse') process.chdir(cwd);
  const ctx = { ...resolveSantaPaths(), session, cwd, thread, identity, mail, boss: identity.role === 'boss' };
  switch (event) {
    case 'SessionStart': return sessionStart(ctx);
    case 'UserPromptSubmit': return promptSubmit(input, ctx);
    case 'PreToolUse': case 'PostToolUse': return toolUse(event, input, ctx);
    case 'Stop': return stop(input, ctx);
    default: return {};
  }
}

async function main(event) {
  console.log = console.error; // stdout is a protocol channel, including during Core config bootstrap.
  let raw = '';
  if (!process.stdin.isTTY) for await (const chunk of process.stdin.setEncoding('utf8')) raw += chunk;
  const input = JSON.parse(raw || '{}');
  if (event === '--publish') return publish(input);
  const output = await dispatchHook(event, input);
  // Flush even large contexts; don't wait for a timed-out Core sync to keep the hook alive.
  if (output === undefined) process.exit(0);
  process.stdout.write(JSON.stringify(output) + '\n', () => process.exit(0));
}

if (require.main === module) main(process.argv[2]).catch(err => {
  console.error(`SantaClaude ${process.argv[2]}: ${err.message}`);
  process.stdout.write('{}\n', () => process.exit(0));
});
module.exports = { dispatchHook, computeHookIdentity, buildSkillSources, resolveSantaPaths, injectSessionIdIntoCommand, commandOf, updatedShellArgs };

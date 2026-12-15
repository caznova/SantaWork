'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { createRequire } = require('node:module');

const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$/;
const home = () => process.env.HOME || os.homedir();
const isDashboardChat = () => process.env.SANTA_DASHBOARD_CHAT === '1';
const sessionIdOf = ctx => String((ctx?.sessionManager?.getSessionId ? ctx.sessionManager.getSessionId() : process.env.PI_SESSION_ID) ?? '');
const cwdOf = ctx => ctx?.cwd || process.cwd();
const warn = err => console.error(`SantaClaude: ${err.message}`);

function detached(cmd, args, env, input) {
  const child = spawn(cmd, args, { env, detached: true, stdio: [input ? 'pipe' : 'ignore', 'ignore', 'ignore'] });
  child.on('error', warn);
  if (input) { child.stdin.on('error', warn); child.stdin.end(JSON.stringify(input)); }
  child.unref();
}

async function capped(promise, ms, fallback) {
  let timer;
  try { return await Promise.race([promise, new Promise(resolve => { timer = setTimeout(() => resolve(fallback), ms); })]); }
  finally { clearTimeout(timer); }
}

function spoolPrompt(sid) {
  const bus = path.join(process.env.SANTAWORK_HOME || path.join(home(), '.santawork'), 'agent-bus');
  try {
    if (JSON.parse(fs.readFileSync(path.join(bus, 'client.json'), 'utf8')).enabled !== true) return;
    const record = { hook_event_name: 'UserPromptSubmit', session_id: sid, santa: { v: 2, ts: Date.now(), ppid: process.ppid } };
    fs.appendFileSync(path.join(bus, 'spool.jsonl'), JSON.stringify(record) + '\n', { mode: 0o600 });
  } catch (err) { if (err.code !== 'ENOENT') warn(err); }
}

module.exports = function santaPiExtension(pi) {
  // Pi may load this file through the agent-dir symlink. Load compiled CommonJS
  // Core via Node (rather than Pi's extension transpiler), and SSOT from this checkout.
  const file = fs.realpathSync(__filename), nativeRequire = createRequire(file);
  const checkout = path.resolve(path.dirname(file), '../../../..');
  const env = process.env;
  const resolveModRoot = nativeRequire(path.join(checkout, 'scripts/claude-mod-root.cjs'));
  const modRoot = resolveModRoot(env.SANTAWORK_ROOT || env.SANTACLAUDE_ROOT || checkout, env);
  if (typeof pi?.events?.on === 'function' && typeof pi?.events?.emit === 'function') {
    const probe = { attached: false };
    pi.events.emit('santaclaude:pi-mod:probe', probe);
    if (probe.attached) return;
    pi.events.on('santaclaude:pi-mod:probe', p => { if (p) p.attached = true; });
  }

  const { COMMANDS, PURPOSES, blockedToolsFor, resolveBossContext, resolveSession, renderRulesMarkdown } =
    nativeRequire(path.join(checkout, 'scripts/render-harness.cjs'));
  const fanout = new Set(blockedToolsFor('pi'));
  const commands = new Map();
  const staticRules = renderRulesMarkdown('pi').trimEnd();
  const owned = /<!-- SANTACLAUDE:START -->[\s\S]*?<!-- SANTACLAUDE:END -->/g;
  const withoutRules = text => text.replace(owned, '').replaceAll(staticRules, '');
  let runtime, mail;
  pi.on('tool_call', (event, ctx) => {
    const session = resolveSession({ cwd: cwdOf(ctx) });
    if (fanout.has(event.toolName) && session.mode === 'project') {
      return { block: true, reason: `[SantaClaude Smart Boss Mode] ${event.toolName} is blocked for native fan-out. Submit a SantaClaude DAG plan from ${session.plansDir}.` };
    }
    if (!mail) return;
    if (event.toolName === 'bash' && typeof event.input?.command === 'string') {
      event.input.command = runtime.injectSessionIntoSantaCommand(event.input.command, sessionIdOf(ctx)) || event.input.command;
      commands.set(event.toolCallId, event.input.command);
    }
    publish('PreToolUse', event, ctx, event.input || {}, '', session.cwd);
  });
  const dist = path.resolve(env.SANTA_CLAUDE_MOD_DIST || path.join(modRoot, 'dist'));
  const swarm = env.SANTA_SWARM === '1';
  if (!swarm) env.SANTA_HARNESS = 'pi';
  env.SANTA_MOD_NAME = 'pi-mod';
  try {
    if (!swarm) runtime = nativeRequire(path.join(dist, 'harness/harnessRuntime.js'));
    if (runtime?.HOOK_POLICY_CONTRACT_VERSION === 2) mail = runtime.promptCapabilities?.(runtime);
  } catch (err) { warn(err); }
  const cli = path.join(dist, 'index.js');
  const policies = new Map();
  function policyFor(event, ctx) {
    const sid = sessionIdOf(ctx);
    const previous = policies.get(sid);
    const system = event.systemPrompt;
    const base = typeof system === 'string' ? withoutRules(system) : '';
    const checker = env.SANTA_ROLE === 'checker' || base.includes('[SantaClaude Checker]');
    const { cwd, mode, plansDir, contextHash, text: policy } = resolveBossContext({ harness: 'pi', cwd: cwdOf(ctx), santaCli: cli,
      role: checker ? 'checker' : 'boss' });
    const response = {};
    const changed = previous?.contextHash !== contextHash;
    if (typeof system === 'string') {
      const supplied = base.includes(policy) || (mode === 'project' && base.includes('[SantaClaude Smart Boss Mode]') &&
        (!previous || !changed || base.includes(plansDir)));
      if (changed && previous?.policy && base.includes(previous.policy)) {
        const rest = base.replace(previous.policy, '');
        response.systemPrompt = rest.includes(policy) ? rest : base.replace(previous.policy, () => policy);
      } else if (base !== system) {
        let replacement = supplied ? '' : policy;
        const replace = () => { const text = replacement; replacement = ''; return text; };
        response.systemPrompt = system.replace(owned, replace).replaceAll(staticRules, replace);
      } else if (!supplied) response.systemPrompt = `${base}\n\n${policy}`;
    } else if (changed && (policy || previous)) response.systemPrompt = policy;
    if (sid && mode !== 'checker') policies.set(sid, { contextHash, policy });
    return { cwd, mode, plansDir, changed, transition: changed && !!previous, response };
  }
  if (!mail) {
    if (!swarm) console.error('SantaClaude: incompatible Core; rebuild claude-mod for fenced first-turn and mail claims');
    pi.on('before_agent_start', (event, ctx) => {
      const { response } = policyFor(event, ctx);
      if (response.systemPrompt !== undefined) return response;
    });
    return;
  }
  const { santaRoot, claudeModRoot, claudeModDist } = runtime.resolveSantaPaths({ adapterDir: checkout });
  const core = name => nativeRequire(path.join(claudeModDist, name));
  const childEnv = () => runtime.hookChildEnv?.() ?? { HOME: home(), PATH: env.PATH };
  const syncLater = () => detached(process.execPath, [cli, 'skill-sync'], childEnv());

  async function attestTyped(prompt, sid) {
    const { rememberFromPrompt, textSha } = core('memory/attest.js');
    const typed = rememberFromPrompt(prompt);
    if (!typed) return;
    const { SantaServicesBridge } = core('services/bridgeClient.js');
    await new SantaServicesBridge().attest({ kind: 'human_typed', actor_kind: 'boss_human',
      text_sha: textSha(typed.text), session_id: sid.slice(0, 100) }, 900);
  }

  for (const cmd of COMMANDS) {
    pi.registerCommand(`santa-${cmd}`, { description: PURPOSES[cmd], handler: async (args, ctx) => {
      if (cmd === 'remember') await attestTyped('/santa-remember ' + (args || ''), sessionIdOf(ctx));
      pi.sendUserMessage(`/skill:santa-${cmd}${args ? ' ' + args : ''}`, { expandPromptTemplates: true,
        ...(ctx.isIdle?.() === false ? { deliverAs: 'followUp' } : {}) });
    } });
  }

  pi.on('session_start', async (_event, ctx) => {
    const sid = sessionIdOf(ctx);
    process.env.PI_SESSION_ID = process.env.CLAUDE_CODE_SESSION_ID = sid;
    const agentDir = process.env.PI_CODING_AGENT_DIR || path.join(home(), '.pi/agent');
    // Registry roots from santa.profile.json (templates/harnesses.json runtime.skillRoots); the
    // PI_CODING_AGENT_DIR override stays as an extra since the registry cannot express it. Older
    // Core runtimes without modSkillRoots fall back to the literal agent skills dir.
    const legacy = [path.join(agentDir, 'skills')];
    const roots = typeof runtime.modSkillRoots === 'function'
      ? [...runtime.modSkillRoots(__dirname, env), path.join(agentDir, 'skills')] : legacy;
    process.env.SANTACLAUDE_SKILL_SOURCES = runtime.buildSkillSources(roots);
    let cold = false;
    if (process.env.SANTA_NO_SPAWN_DAEMONS !== '1' && !isDashboardChat()) {
      cold = !await runtime.queryDashboardJson('/api/status');
      const { daemonEnv } = core('memory/memoryContext.js');
      const python = process.env.SANTA_PYTHON_BIN || 'python3';
      if (cold) detached(python, [process.env.SANTA_DASHBOARD_SCRIPT || path.join(santaRoot, 'dashboard/server.py')], daemonEnv());
      detached(python, [process.env.SANTA_WATCHER_SCRIPT || path.join(santaRoot, 'scripts/ensure-project-watcher.py'), '--path', cwdOf(ctx)], daemonEnv());
    }
    async function register() {
      const body = { harness: 'pi', session_id: sid, title: pi.getSessionName?.() || null, renew: false };
      for (const wait of cold ? [200, 250, 400] : [0]) {
        if (wait) await new Promise(resolve => setTimeout(resolve, wait));
        const reg = await runtime.queryDashboardJson('/api/session/register', body);
        if (reg) return reg;
      }
    }
    if (isDashboardChat()) {
      await register();
      return;
    }
    const { AutoSkillLearner } = core('skills/autoSkillLearner.js');
    const timeout = Symbol('timeout');
    const [reg, sync] = await Promise.all([register(), capped(new AutoSkillLearner().syncDiscoveredSkills().catch(warn), 1400, timeout)]);
    if (sync === timeout) syncLater();
    if (ctx?.hasUI) ctx.ui?.setStatus?.('santaclaude', `🎅 SantaClaude${reg?.n ? ' #' + reg.n : ''}`);
  });

  pi.on('input', async (event, ctx) => {
    if (event?.source !== 'extension' && typeof event?.text === 'string') {
      await attestTyped(event.text.replace(/^\/skill:santa-remember(?=\s|$)/, '/santa-remember'), sessionIdOf(ctx));
    }
    return { action: 'continue' };
  });

  const active = new Map();
  const anonSettled = new Map();
  pi.on('before_agent_start', async (event, ctx) => {
    if (event?.messageType !== 'user' && typeof event?.prompt !== 'string') return;
    const sid = sessionIdOf(ctx), prompt = event.prompt || '';
    const turn = { sid, turnId: event.turnId };
    const { cwd, mode, plansDir, changed, transition, response } = policyFor(event, ctx);
    const enrich = mode !== 'checker' && prompt.trim() && !prompt.trimStart().startsWith('/');
    const token = enrich ? runtime.reserveFirstTurn('pi', sid).token : undefined;
    const publication = token || require('node:crypto').randomUUID();
    turn.token = token;
    active.set(publication, turn);
    if (mode === 'checker') return response.systemPrompt === undefined ? undefined : response;
    const bus = !isDashboardChat() && SAFE_ID.test(sid) && process.env.SANTA_BUS !== '0';
    if (bus) spoolPrompt(sid);
    try {
      if (bus) turn.handle = mail.claimPendingMail({ session_id: sid });
      const parts = turn.handle ? [turn.handle.additionalContext] : [];
      if (enrich && (token || changed) && mode === 'project') {
        fs.mkdirSync(plansDir, { recursive: true });
        if (token && !(response.systemPrompt ?? event.systemPrompt ?? '').includes(plansDir)) {
          parts.push(`[SantaClaude Project Paths: plans_dir=${plansDir}; santa_cli=${cli}]`);
        }
      }
      if (enrich && (token || !transition)) {
        const log = console.log;
        let mod;
        try { console.log = console.error; mod = new (core('index.js').SantaClaudeMod)(); }
        finally { console.log = log; }
        const result = await mod.buildPromptContext(prompt, { firstTurn: !!token, sessionId: sid, harness: 'pi', cwd });
        if (token && !result?.text) throw new Error('Missing first-turn context');
        if (result?.text) parts.push(result.text);
      }
      if (!parts.length) return response;
      const message = { customType: 'santaclaude-context', content: parts.join('\n\n'), display: false };
      if (!active.has(publication)) return response;
      if (token && !runtime.publishFirstTurn('pi', sid, token)) throw new Error('Discarded stale Pi first context');
      message.details = { publication };
      turn.content = message.content;
      return { ...response, message };
    } catch (err) {
      if (active.has(publication)) {
        if (token) runtime.releaseFirstTurn('pi', sid, token);
        if (turn.handle) mail.releaseMailClaim(turn.handle);
        turn.token = turn.handle = undefined;
      }
      warn(err);
      return response;
    }
  });

  pi.on('message_start', ({ message }, ctx) => {
    if (message?.customType !== 'santaclaude-context') return;
    const publication = message.details?.publication, claim = active.get(publication);
    if (!claim?.content || claim.started || claim.sid !== sessionIdOf(ctx)) return;
    if (message.content !== claim.content) {
      claim.ambiguous = true;
      return;
    }
    claim.started = true;
    const { sid, token, handle } = claim;
    if (token) runtime.completeFirstTurn('pi', sid, token);
    if (handle) mail.acknowledgeMailClaim(handle);
    claim.content = claim.handle = claim.token = undefined;
  });

  function publish(type, event, ctx, input, output = '', cwd = resolveSession({ cwd: cwdOf(ctx) }).cwd) {
    const sid = sessionIdOf(ctx);
    const identity = runtime.computeHookIdentity({ harness: 'pi', rawSessionId: sid });
    const body = runtime.buildRedactedEventPayload({ ...identity, harness: 'pi', eventType: type, cwd,
      model: ctx?.model && `${ctx.model.provider}/${ctx.model.id}`, toolName: event.toolName,
      toolInput: input, toolOutput: output, status: type === 'PostToolUse' ? (event.isError ? 'error' : 'completed') : undefined });
    void runtime.postDashboardJson('/api/events', body, { unref: true });
  }

  pi.on('tool_execution_end', (event, ctx) => {
    const cmd = commands.get(event.toolCallId), sid = sessionIdOf(ctx);
    commands.delete(event.toolCallId);
    const result = event.result;
    const output = Array.isArray(result?.content) ? result.content.filter(c => c?.type === 'text').map(c => c.text).join('\n') : result ?? '';
    publish('PostToolUse', event, ctx, cmd ? { command: cmd } : '', output);
    if (event.toolName === 'bash' && cmd) {
      const { attestationForToolCall } = core('memory/attest.js');
      const att = attestationForToolCall({ tool_name: 'Bash', tool_input: { command: cmd }, tool_response: output }, 'boss', sid.slice(0, 8), sid);
      if (att) { const { SantaServicesBridge } = core('services/bridgeClient.js'); void new SantaServicesBridge().attest(att, 900).catch(warn); }
    }
  });

  function finish(publication, sid, uncertain = false) {
    const claim = active.get(publication);
    if (!claim || claim.sid !== sid) return;
    active.delete(publication);
    if (claim.started) return;
    if (uncertain && claim.content) claim.ambiguous = true;
    if (claim.token) {
      if (claim.ambiguous) runtime.completeFirstTurn('pi', sid, claim.token);
      else runtime.releaseFirstTurn('pi', sid, claim.token);
    }
    if (claim.handle && !claim.ambiguous) mail.releaseMailClaim(claim.handle);
  }
  function drainCompletedCohort(sid) {
    const remaining = [...active].filter(([, turn]) => turn.sid === sid);
    if (!remaining.length) {
      anonSettled.delete(sid);
      return;
    }
    const settled = anonSettled.get(sid) || 0;
    if (settled > 0 && settled >= remaining.length && remaining.every(([, turn]) => !turn.token && !turn.handle)) {
      anonSettled.delete(sid);
      for (const [key] of remaining) finish(key, sid, true);
    }
  }
  function settle(event, sid) {
    const publication = event?.publication ?? event?.details?.publication ?? event?.message?.details?.publication;
    const matches = [...active].filter(([, turn]) => turn.sid === sid);
    if (publication != null) {
      const turn = active.get(publication);
      if (turn && (event.turnId == null || turn.turnId == null || turn.turnId === event.turnId)) {
        finish(publication, sid, event.aborted !== true);
        drainCompletedCohort(sid);
      }
    } else if (event?.turnId != null) {
      const turns = matches.filter(([, turn]) => turn.turnId === event.turnId);
      if (turns.length === 1) {
        finish(turns[0][0], sid, event.aborted !== true);
        drainCompletedCohort(sid);
      }
    } else if (matches.length === 1 && !matches[0][1].unidentified && !(anonSettled.get(sid) || 0)) {
      finish(matches[0][0], sid, event?.aborted !== true);
      anonSettled.delete(sid);
    } else if (matches.length > 0) {
      for (const [, turn] of matches) turn.unidentified = true;
      anonSettled.set(sid, (anonSettled.get(sid) || 0) + 1);
      drainCompletedCohort(sid);
    }
  }
  pi.on('session_shutdown', (_, ctx) => {
    const sid = sessionIdOf(ctx);
    policies.delete(sid);
    anonSettled.delete(sid);
    const matches = [...active].filter(([, turn]) => turn.sid === sid);
    for (const [key, turn] of matches) finish(key, sid, matches.length > 1 || turn.unidentified);
  });
  pi.on('agent_settled', (event, ctx) => {
    settle(event, sessionIdOf(ctx));
    if (isDashboardChat()) return;
    syncLater();
    detached('/bin/sh', [path.join(claudeModRoot, 'hooks/hook-spool.sh')], { ...childEnv(), SANTA_HOOK_V: '2', SANTA_HOOK_EVENT: 'Stop' },
      { hook_event_name: 'Stop', session_id: sessionIdOf(ctx), transcript_path: ctx?.sessionManager?.getSessionFile?.() || '', cwd: cwdOf(ctx) });
  });
};

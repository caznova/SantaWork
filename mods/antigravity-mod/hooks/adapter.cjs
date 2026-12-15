#!/usr/bin/env node
'use strict';
process.env.SANTA_HARNESS = 'agy';
process.env.SANTA_MOD_NAME = 'antigravity-mod';

/**
 * SantaClaude Harness Adapter for Google Antigravity (`hooks.json` command entrypoint).
 *
 * Translates Antigravity's camelCase hook payloads (`SessionStart`, `PreInvocation`,
 * `PreToolUse`, `PostToolUse`, `Stop`) to/from `mods/claude-mod/dist/*` modules and CLI
 * without modifying a single byte of SantaClaude Core.
 */

const crypto = require('node:crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn, spawnSync } = require('child_process');
const { fileURLToPath } = require('url');
const { resolveSession, resolveBossContext, blockedToolsFor, santaworkHome } = require('../../../scripts/render-harness.cjs');
const resolveModRoot = require('../../../scripts/claude-mod-root.cjs');

const SAFE_SESSION_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$/;
const TRANSCRIPT_TAIL_BYTES = 256 * 1024;
const USER_REQUEST_TAG_RE = /<USER_REQUEST>\s*([\s\S]*?)\s*<\/USER_REQUEST>/;
const HUMAN_REMEMBER_RE = /^\/(?:santaclaude:(?:santa-)?)?(?:santa-)?remember(?:\s+([\s\S]*))?$/;
// Tool hooks can run before Core is built. Never fall back to publishing raw tool data.
const checkout = path.resolve(__dirname, '../../..');
const bootstrapRoot = resolveModRoot(process.env.SANTAWORK_ROOT || process.env.SANTACLAUDE_ROOT || checkout);
const runtimeFile = path.join(process.env.SANTA_CLAUDE_MOD_DIST || path.join(bootstrapRoot, 'dist'), 'harness/harnessRuntime.js');
let runtime;
try { runtime = require(runtimeFile); }
catch (err) { console.error(`SantaClaude: incompatible Core: ${err.message}`); }

/**
 * Resolve SantaClaude repo root, `mods/claude-mod/`, and `mods/claude-mod/dist/` even when run via symlink
 * under `~/.gemini/config/plugins/santaclaude`.
 */
function resolveSantaPaths(env = process.env) {
  if (runtime?.resolveSantaPaths) return runtime.resolveSantaPaths({ adapterDir: __dirname, env });
  const santaRoot = env.SANTAWORK_ROOT || env.SANTACLAUDE_ROOT || checkout;
  const claudeModRoot = resolveModRoot(santaRoot, env);
  return { santaRoot, claudeModRoot, claudeModDist: env.SANTA_CLAUDE_MOD_DIST || path.join(claudeModRoot, 'dist') };
}

/**
 * Build `SANTACLAUDE_SKILL_SOURCES` ensuring `~/.gemini/config/skills` is always included:
 * registry roots from santa.profile.json (templates/harnesses.json runtime.skillRoots); older Core
 * runtimes without modSkillRoots (or a missing runtime) fall back to the literal folder.
 */
function buildSkillSources(env = process.env) {
  const home = env.HOME || os.homedir();
  const agySkillsDir = path.join(home, '.gemini', 'config', 'skills');
  const legacy = [agySkillsDir];
  const roots = runtime && typeof runtime.modSkillRoots === 'function' ? runtime.modSkillRoots(__dirname, env) : legacy;
  return runtime ? runtime.buildSkillSources(roots, env) : agySkillsDir;
}

/**
 * Extract primary workspace CWD from Antigravity hook stdin (`workspacePaths[0]`).
 */
function workspacePath(input) {
  const raw = Array.isArray(input?.workspacePaths) && input.workspacePaths.length > 0
    ? String(input.workspacePaths[0] || '')
    : String(input?.cwd || '');
  if (!raw) return process.cwd();
  if (raw.startsWith('file://')) {
    try {
      return /^file:\/\/(?:localhost)?\//i.test(raw)
        ? decodeURIComponent(raw.replace(/^file:\/\/(?:localhost)?/i, '').split(/[?#]/)[0]) : fileURLToPath(raw);
    } catch { /* fallback below */ }
  }
  return raw;
}

function resolveWorkspaceCwd(input) {
  return resolveSession({ cwd: workspacePath(input) }).cwd;
}

/**
 * Read JSON payload from stdin with a timeout guard for interactive/manual invocations.
 */
function readStdinJson(timeoutMs = 1000) {
  return new Promise(resolve => {
    if (process.stdin.isTTY) return resolve({});
    let raw = '';
    let settled = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      try {
        resolve(raw.trim() ? JSON.parse(raw) : {});
      } catch {
        resolve({});
      }
    };
    const timer = setTimeout(finish, timeoutMs);
    process.stdin.setEncoding('utf8');
    process.stdin.on('data', chunk => { raw += chunk; });
    process.stdin.on('end', () => { clearTimeout(timer); finish(); });
    process.stdin.on('error', () => { clearTimeout(timer); finish(); });
  });
}

/**
 * Map Antigravity conversation + swarm/subagent env to SantaClaude's `{ sessionId, agentId, role }`.
 * Mirrors `hookIdentity()` in `mods/claude-mod/src/index.ts`, with full `SANTA_SWARM=1` support for `agy` workers.
 */
function computeHookIdentity(input, env = process.env) {
  const convId = String(input?.conversationId || env.ANTIGRAVITY_CONVERSATION_ID || env.CLAUDE_SESSION_ID || 'main').trim() || 'main';
  const subagentId = input?.agentId || env.ANTIGRAVITY_SUBAGENT_ID;
  if (runtime) return runtime.computeHookIdentity({ harness: 'agy', rawSessionId: convId, env, subagentId,
    subagentType: input?.agentType || env.ANTIGRAVITY_SUBAGENT_TYPE });
  // Unbuilt Core: retain native guard decisions but do not attribute telemetry to an invented actor.
  return { sessionId: convId, agentId: 'unknown', role: env.SANTA_SWARM === '1' ? 'swarm' : subagentId ? 'subagent' : 'boss' };
}

/**
 * Inject `CLAUDE_CODE_SESSION_ID=<conversationId>` when `run_command` invokes `mods/claude-mod/dist/index.js`.
 * Returns the rewritten `CommandLine` string, or `null` when no rewrite is needed.
 */
function injectSessionIdIntoCommand(commandLine, conversationId, env = process.env) {
  return !env.CLAUDE_CODE_SESSION_ID && runtime
    ? runtime.injectSessionIntoSantaCommand(commandLine, conversationId) : null;
}

/**
 * Read the tail of a JSONL file and return parsed JSON records in order.
 */
function readJsonlTail(filePath, maxBytes = TRANSCRIPT_TAIL_BYTES) {
  if (!filePath) return [];
  let fd = null;
  try {
    fd = fs.openSync(filePath, 'r');
    const size = fs.fstatSync(fd).size;
    if (size <= 0) return [];
    const len = Math.min(size, maxBytes);
    const offset = size - len;
    const buf = Buffer.alloc(len);
    fs.readSync(fd, buf, 0, len, offset);
    let text = buf.toString('utf8');
    if (offset > 0) {
      const nl = text.indexOf('\n');
      text = nl >= 0 ? text.slice(nl + 1) : '';
    }
    const out = [];
    for (const line of text.split('\n')) {
      const trimmed = line.trim();
      if (!trimmed.startsWith('{')) continue;
      try {
        out.push(JSON.parse(trimmed));
      } catch { /* ignore partial line */ }
    }
    return out;
  } catch {
    return [];
  } finally {
    if (fd !== null) {
      try { fs.closeSync(fd); } catch { /* ignore */ }
    }
  }
}

/**
 * Extract tool output string from `transcriptPath` (and `transcript_full.jsonl` when truncated)
 * for Antigravity `PostToolUse` hooks.
 */
function extractToolOutputFromTranscript(transcriptPath, stepIdx, toolName) {
  if (!transcriptPath || !Number.isInteger(stepIdx)) return '';
  const entries = readJsonlTail(transcriptPath);
  if (!entries.length) return '';

  const stepOf = rec => (typeof rec?.step_index === 'number' ? rec.step_index
    : typeof rec?.stepIdx === 'number' ? rec.stepIdx : null);

  // Older agy versions encode results as GENERIC. Only accept those at the exact hook step.
  const correlated = rec => {
    const name = rec?.toolCall?.name || rec?.tool_name || rec?.toolName;
    return stepOf(rec) === stepIdx && (!name || !toolName || name === toolName)
      && ['GENERIC', 'TOOL_CALL', 'TOOL', 'TOOL_RESULT'].includes(rec?.type);
  };
  let matched = entries.findLast(correlated);
  if (!matched) return '';

  // When `transcript.jsonl` truncated `content`, read the full record from sibling `transcript_full.jsonl`
  if (Array.isArray(matched.truncated_fields) && matched.truncated_fields.includes('content')) {
    const fullPath = path.join(path.dirname(transcriptPath), 'transcript_full.jsonl');
    const targetStep = stepOf(matched);
    if (targetStep !== null && fs.existsSync(fullPath)) {
      const fullEntries = readJsonlTail(fullPath, TRANSCRIPT_TAIL_BYTES * 4);
      const fullMatch = fullEntries.findLast(correlated);
      if (fullMatch) matched = fullMatch;
    }
  }

  const raw = matched.tool_response ?? matched.output ?? matched.result ?? matched.content ?? '';
  return typeof raw === 'string' ? raw : JSON.stringify(raw);
}

/**
 * Clean Antigravity `<USER_REQUEST>...</USER_REQUEST>` wrapper if present around user input.
 */
function cleanUserPrompt(rawPrompt) {
  const s = String(rawPrompt || '');
  const m = s.match(USER_REQUEST_TAG_RE);
  return (m ? m[1] : s).trim();
}

/**
 * Per-conversation turn state file path (`~/.santawork/sessions/agy-<sid>.turn.json`).
 */
function turnStateFile(conversationId, env = process.env) {
  const safe = runtime.sessionKey('turn', 'agy', conversationId);
  return path.join(santaworkHome(env), 'sessions', `agy-${safe}.turn.json`);
}

function readTurnState(conversationId, env = process.env) {
  try {
    return JSON.parse(fs.readFileSync(turnStateFile(conversationId, env), 'utf8'));
  } catch {
    return null;
  }
}

const inputDigest = input => crypto.createHash('sha256').update(String(input || '')).digest('hex');

function writeTurnState(conversationId, state, env = process.env) {
  if (!conversationId?.trim() || !runtime?.sessionKey) return;
  const file = turnStateFile(conversationId, env);
  const temp = `${file}.${crypto.randomUUID()}.tmp`;
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
    // Stop may have read a legacy state file containing the raw prompt. Do not copy that field.
    const { lastUserInput, ...safeState } = state;
    fs.writeFileSync(temp, JSON.stringify(safeState), { flag: 'wx', mode: 0o600 });
    fs.renameSync(temp, file);
  } catch { /* never break hook on state write error */ }
  finally { try { fs.unlinkSync(temp); } catch { /* renamed or never created */ } }
}

/**
 * Inspect `transcriptPath` tail to locate the latest `USER_INPUT` step and check whether any
 * model/tool steps already executed after it in the current turn.
 */
function inspectTranscriptTurn(transcriptPath) {
  const entries = readJsonlTail(transcriptPath);
  if (!entries.length) {
    return { hasTranscript: false, lastUserStepIdx: null, hasModelOrToolAfterUser: false, lastUserContent: '' };
  }
  let lastUserPos = -1;
  let lastUserStepIdx = null;
  let lastUserContent = '';
  for (let i = entries.length - 1; i >= 0; i--) {
    const e = entries[i];
    if (e?.type === 'USER_INPUT' || e?.source === 'USER_EXPLICIT' || e?.role === 'user') {
      lastUserPos = i;
      lastUserStepIdx = typeof e.step_index === 'number' ? e.step_index : i;
      lastUserContent = typeof e.content === 'string' ? e.content : '';
      break;
    }
  }
  if (lastUserPos < 0) {
    return { hasTranscript: true, lastUserStepIdx: null, hasModelOrToolAfterUser: false, lastUserContent: '' };
  }
  let hasModelOrToolAfterUser = false;
  for (let j = lastUserPos + 1; j < entries.length; j++) {
    const step = entries[j];
    if (
      step?.type === 'PLANNER_RESPONSE' ||
      step?.type === 'GENERIC' ||
      step?.type === 'TOOL_RESULT' ||
      step?.role === 'assistant' ||
      (Array.isArray(step?.tool_calls) && step.tool_calls.length > 0)
    ) {
      hasModelOrToolAfterUser = true;
      break;
    }
  }
  return { hasTranscript: true, lastUserStepIdx, hasModelOrToolAfterUser, lastUserContent };
}

/**
 * Determine whether a `PreInvocation` call is at the start of a User Turn (true)
 * vs a subsequent tool-loop continuation within the same User Turn (false).
 */
function isStartOfUserTurn(input, prevState) {
  const tx = inspectTranscriptTurn(input?.transcriptPath);

  // 1. Transcript ground truth: if model/tool steps already ran since the latest USER_INPUT, we are in a tool loop.
  if (tx.hasTranscript && tx.lastUserStepIdx !== null) {
    if (tx.hasModelOrToolAfterUser) return { start: false, tx };
    if (prevState && prevState.lastInjectedUserStepIdx === tx.lastUserStepIdx && prevState.turnOpen) {
      return { start: false, tx };
    }
    if (!prevState || prevState.lastInjectedUserStepIdx !== tx.lastUserStepIdx) {
      return { start: true, tx };
    }
  }

  const invNum = typeof input?.invocationNum === 'number' ? input.invocationNum : undefined;
  const initSteps = typeof input?.initialNumSteps === 'number' ? input.initialNumSteps : undefined;

  // 2. Session turn state comparison (`Stop` sets `turnOpen: false, closedByStop: true`).
  if (prevState) {
    if (prevState.turnOpen) {
      if (initSteps !== undefined && typeof prevState.lastInitialNumSteps === 'number') {
        return { start: initSteps > prevState.lastInitialNumSteps, tx };
      }
      if (invNum !== undefined) {
        if (invNum > 1) return { start: false, tx };
        if (
          prevState.lastInvocationNum === invNum &&
          inputDigest(input?.lastUserInput) === prevState.lastUserInputSha256
        ) {
          return { start: false, tx };
        }
        return { start: true, tx };
      }
      return { start: false, tx };
    }
    if (prevState.closedByStop) {
      return { start: true, tx };
    }
  }

  // 3. Cold invocation with no prior state file: invocationNum <= 1 (or omitted) is turn start; > 1 is mid-loop.
  if (invNum !== undefined && invNum > 1) {
    return { start: false, tx };
  }
  return { start: true, tx };
}

/**
 * Parse a human-typed `/remember` prompt across both Claude (`/santaclaude:remember`)
 * and Antigravity (`/santa-remember`, `/santaclaude:santa-remember`, `/remember`) forms
 * using `mods/claude-mod/dist/memory/attest.js` primitives.
 */
function parseHumanRemember(prompt, attestMod) {
  const text = String(prompt || '').trim();
  if (!text) return null;
  const direct = attestMod.rememberFromPrompt(text);
  if (direct) return direct;
  const m = text.match(HUMAN_REMEMBER_RE);
  if (!m) return null;
  const parsed = attestMod.parseRememberArgs(attestMod.shellWords(m[1] || ''));
  return parsed && parsed.text ? parsed : null;
}

/**
 * Spawn a detached fire-and-forget process with `stdio: 'ignore'` and `unref()`.
 */
function spawnDetached(cmd, args, env = process.env, job) {
  try {
    const child = spawn(cmd, args, {
      detached: true,
      stdio: job ? ['pipe', 'ignore', 'ignore'] : 'ignore',
      env: runtime?.hookChildEnv?.(env, !!job?.attestation) ?? { HOME: env.HOME, PATH: env.PATH, SANTA_DASHBOARD_PORT: env.SANTA_DASHBOARD_PORT },
    });
    child.on('error', () => {});
    if (job) {
      child.stdin.on('error', () => {});
      child.stdin.end(JSON.stringify(job));
    }
    child.unref();
    return child.pid || null;
  } catch {
    return null;
  }
}

/**
 * Detached background worker entrypoint (`node adapter.cjs --detached-worker`, JSON on stdin):
 * posts `/api/events` to Dashboard and optional `attest` to SantaServicesBridge without blocking
 * `PreToolUse` / `PostToolUse` hook return.
 */
async function runDetachedWorker(job) {
  const tasks = [];
  if (job.eventBody) {
    if (runtime) tasks.push(runtime.postDashboardJson('/api/events', job.eventBody));
    else {
      try {
        const { resolveModConnection, authHeaders } = require(path.resolve(__dirname, '../../../scripts/mod_config.cjs'));
        const conn = resolveModConnection({ modName: 'antigravity-mod', modDir: path.resolve(__dirname, '..'), env: process.env, home: process.env.HOME });
        tasks.push(fetch(`${conn.serverUrl}/api/events`, { method: 'POST', redirect: 'error',
          headers: { 'Content-Type': 'application/json', ...authHeaders(conn.authToken) }, body: JSON.stringify(job.eventBody), signal: AbortSignal.timeout(1500),
        }).then(res => res.body?.cancel()));
      } catch { /* never crash background worker */ }
    }
  }
  if (job.attestation && job.claudeModDist) {
    tasks.push((async () => {
      try {
        const { SantaServicesBridge } = require(path.join(job.claudeModDist, 'services', 'bridgeClient.js'));
        await new SantaServicesBridge().attest(job.attestation, 1500);
      } catch { /* never crash background worker */ }
    })());
  }
  await Promise.allSettled(tasks);
}

function promptCapabilities() {
  const mail = runtime?.HOOK_POLICY_CONTRACT_VERSION === 2 && runtime.promptCapabilities?.(runtime);
  if (!mail) console.error('SantaClaude: incompatible Core; rebuild claude-mod for fenced first-turn and mail claims');
  return mail;
}

/**
 * 1. `SessionStart` handler
 * - Wake Dashboard `:19898`
 * - `syncDiscoveredSkills()` (with `~/.gemini/config/skills` in `SANTACLAUDE_SKILL_SOURCES`)
 * - `ensure-project-watcher.py`
 * - Register session (`/api/session/register`)
 */
async function handleSessionStart(input) {
  if (!promptCapabilities()) return {};
  const { santaRoot, claudeModDist } = resolveSantaPaths();
  const cwd = resolveWorkspaceCwd(input);
  try { process.chdir(cwd); } catch { /* ignore */ }

  const skillSources = buildSkillSources();
  process.env.SANTACLAUDE_SKILL_SOURCES = skillSources;

  const { daemonEnv } = require(path.join(claudeModDist, 'memory', 'memoryContext.js'));
  const { AutoSkillLearner } = require(path.join(claudeModDist, 'skills', 'autoSkillLearner.js'));
  const { formatSyncResult } = require(path.join(claudeModDist, 'index.js'));

  const isSwarm = process.env.SANTA_SWARM === '1';
  const conversationId = String(input?.conversationId || '').trim();
  const pythonBin = process.env.SANTA_PYTHON_BIN || 'python3';

  // Reset turn state cleanly at SessionStart
  if (conversationId) {
    writeTurnState(conversationId, {
      turnOpen: false,
      closedByStop: true,
      lastInitialNumSteps: null,
      lastInvocationNum: null,
      lastInjectedUserStepIdx: null,
      lastUserInputSha256: null,
    });
  }

  // 1. Wake Dashboard :19898 if unreachable
  let dashUp = false;
  const probe = await runtime.queryDashboardJson('/api/status', undefined, { timeoutMs: 700 });
  if (probe) {
    dashUp = true;
  } else if (process.env.SANTA_NO_SPAWN_DAEMONS !== '1') {
    const dashScript = process.env.SANTA_DASHBOARD_SCRIPT || path.join(santaRoot, 'dashboard', 'server.py');
    if (fs.existsSync(dashScript)) {
      spawnDetached(pythonBin, [dashScript], daemonEnv());
      await new Promise(r => setTimeout(r, 200));
    }
  }

  // 2. Provision project Code Index watcher (boss sessions only; swarm worktrees are ephemeral)
  if (!isSwarm && process.env.SANTA_NO_SPAWN_DAEMONS !== '1') {
    const watcherScript = process.env.SANTA_WATCHER_SCRIPT || path.join(santaRoot, 'scripts', 'ensure-project-watcher.py');
    if (fs.existsSync(watcherScript)) {
      spawnDetached(pythonBin, [watcherScript, '--path', cwd], daemonEnv());
    }
  }

  // 3. `syncDiscoveredSkills()` + 4. `registerSession()` in parallel within startup budget
  let syncTimedOut = false;
  const syncPromise = (async () => {
    try {
      const learner = new AutoSkillLearner();
      return await learner.syncDiscoveredSkills();
    } catch {
      return null;
    }
  })();

  const regPromise = (async () => {
    if (isSwarm || !conversationId) return null;
    const body = { harness: 'agy', session_id: conversationId, title: null, renew: false };
    let res = await runtime.queryDashboardJson('/api/session/register', body);
    if (!res && !dashUp) {
      await new Promise(r => setTimeout(r, 150));
      res = await runtime.queryDashboardJson('/api/session/register', body, { timeoutMs: 600 });
    }
    return res;
  })();

  const [syncRes, sessionReg] = await Promise.all([
    Promise.race([
      syncPromise,
      new Promise(resolve => setTimeout(() => { syncTimedOut = true; resolve(null); }, 1400)),
    ]),
    regPromise,
  ]);

  // If inline skill sync exceeded startup budget, finish asynchronously in detached background
  if (syncTimedOut && !isSwarm) {
    spawnDetached(process.execPath, [path.join(claudeModDist, 'index.js'), 'skill-sync'], {
      ...process.env,
      SANTACLAUDE_SKILL_SOURCES: skillSources,
    });
  }

  const lines = [];
  if (syncRes && (syncRes.synced?.length || syncRes.failed?.length || syncRes.removed?.length)) {
    lines.push(formatSyncResult(syncRes));
  }
  if (lines.length === 0) return {};

  return {
    injectSteps: [
      {
        systemMessage: {
          systemMessage: lines.join('\n'),
        },
      },
    ],
  };
}

/**
 * 2. `PreInvocation` handler
 * - Runs ONLY at the start of a User Turn (suppresses duplicate injection during tool loops)
 */
async function handlePreInvocation(input) {
  const mail = promptCapabilities();
  if (!mail) return {};
  const conversationId = String(input?.conversationId || '');
  process.env.ANTIGRAVITY_CONVERSATION_ID = conversationId;
  const prevState = readTurnState(conversationId);
  const { start, tx } = isStartOfUserTurn(input, prevState);

  if (!start) {
    return {};
  }

  const rawPrompt = input?.lastUserInput || tx.lastUserContent || '';
  const prompt = cleanUserPrompt(rawPrompt);

  const markTurn = () => writeTurnState(conversationId, {
    turnOpen: true,
    closedByStop: false,
    lastInitialNumSteps: typeof input?.initialNumSteps === 'number' ? input.initialNumSteps : null,
    lastInvocationNum: typeof input?.invocationNum === 'number' ? input.invocationNum : 1,
    lastInjectedUserStepIdx: tx.lastUserStepIdx,
    lastUserInputSha256: inputDigest(input?.lastUserInput),
  });

  const { claudeModDist } = resolveSantaPaths();
  const session = resolveBossContext({ harness: 'agy', cwd: workspacePath(input), santaCli: path.join(claudeModDist, 'index.js') });
  const { cwd } = session;
  try { process.chdir(cwd); } catch { /* ignore */ }

  const isSwarm = process.env.SANTA_SWARM === '1';

  // Optional local Agent Bus `UserPromptSubmit` lifecycle publication (never spools prompt text)
  if (!isSwarm && process.env.SANTA_BUS !== '0' && SAFE_SESSION_ID_RE.test(conversationId)) {
    const busRoot = path.join(santaworkHome(), 'agent-bus');
    try {
      const cfg = JSON.parse(fs.readFileSync(path.join(busRoot, 'client.json'), 'utf8'));
      if (cfg?.enabled === true) {
        fs.appendFileSync(
          path.join(busRoot, 'spool.jsonl'),
          JSON.stringify({
            hook_event_name: 'UserPromptSubmit',
            session_id: conversationId,
            santa: { v: 2, ts: Date.now(), ppid: process.ppid },
          }) + '\n'
        );
      }
    } catch { /* non-blocking optional lifecycle spool */ }
  }

  const attestMod = require(path.join(claudeModDist, 'memory', 'attest.js'));
  const { SantaServicesBridge } = require(path.join(claudeModDist, 'services', 'bridgeClient.js'));

  // Knowledge Gate: human-typed `/remember` | `/santa-remember` | `/santaclaude:remember` shadow attestation
  if (!isSwarm && prompt) {
    const typed = parseHumanRemember(prompt, attestMod);
    if (typed) {
      await Promise.race([
        new SantaServicesBridge().attest({
          kind: 'human_typed',
          actor_kind: 'boss_human',
          text_sha: attestMod.textSha(typed.text),
          session_id: conversationId.slice(0, 100) || undefined,
        }),
        new Promise(r => setTimeout(r, 900)),
      ]);
    }
  }


  // Slash commands skip heavy JIT skill/memory enrichment (same policy as `mods/claude-mod` prompt-submit)
  const skipFirst = !prompt || prompt.startsWith('/');

  const safeSid = conversationId.replace(/[^a-z0-9_-]/gi, '_');
  const output = await runtime.firstTurnHook('agy', conversationId, async (firstTurn, mailContext, policy) => {
    const { rememberFirstPrompt } = require(path.join(claudeModDist, 'hooks', 'sessionTitle.js'));
    if (firstTurn && !isSwarm) {
      rememberFirstPrompt(conversationId, prompt);
    }

    const { SantaClaudeMod } = require(path.join(claudeModDist, 'index.js'));
    const [ctx] = await Promise.all([
      skipFirst || (policy && !firstTurn) ? null : new SantaClaudeMod().buildPromptContext(prompt, { firstTurn, sessionId: safeSid, harness: 'agy', cwd }),
      // Keep boss session registered if dashboard restarted mid-conversation
      !skipFirst && !isSwarm && SAFE_SESSION_ID_RE.test(conversationId)
        ? runtime.queryDashboardJson('/api/session/register', { harness: 'agy', session_id: conversationId, title: null, renew: false })
        : Promise.resolve(null),
    ]);

    if (policy && session.mode === 'project') fs.mkdirSync(session.plansDir, { recursive: true });
    const systemMessage = [policy, ctx?.text, mailContext].filter(Boolean).join('\n\n');
    return systemMessage ? { injectSteps: [{ systemMessage: { systemMessage } }] } : {};
  }, require.main === module, { skipFirst, session: isSwarm ? undefined : session, mail: !skipFirst && !isSwarm && SAFE_SESSION_ID_RE.test(conversationId) ? mail : undefined });
  markTurn();
  return output;
}

// Match the agy blockedFanout entries in templates/harnesses.json. Specialist
// subagents do not create peer workers and remain available to the boss.
function checkSmartBossToolGuard(toolName, args, role, session, claudeModDist) {
  const fanout = blockedToolsFor('agy').includes(toolName) && (toolName !== 'invoke_subagent'
    || (args.TypeName === 'self' && ['branch', 'share'].includes(args.Workspace)));
  if (!fanout || role !== 'boss' || session.mode !== 'project') return null;
  const santaCli = path.join(claudeModDist, 'index.js');
  return {
    decision: 'deny',
    reason: `[SantaClaude Smart Boss Mode] ${toolName} is blocked for native fan-out. Write the plan in ${session.plansDir} and submit it with ${santaCli}.`,
  };
}

function publishToolEvent(eventType, input, cwd, toolName, toolInput, toolOutput, claudeModDist, attestation) {
  const identity = computeHookIdentity(input);
  const status = eventType === 'PostToolUse' ? (input?.error ? 'error' : 'completed') : undefined;
  const eventBody = runtime ? runtime.buildRedactedEventPayload({ ...identity, eventType, harness: 'agy',
    cwd, model: input?.modelName, toolName, toolInput, toolOutput, status }) : {
    // No canonical redactor available: omit all free-form tool fields rather than risk leaking a credential.
    timestamp: Date.now() / 1000, event_type: eventType, harness: 'agy', session_id: identity.sessionId,
    agent_id: identity.agentId, role: identity.role, tool_input: '[REDACTED]', tool_output: '[REDACTED]', status,
  };
  spawnDetached(process.execPath, [__filename, '--detached-worker'], process.env, { claudeModDist, eventBody, attestation });
  return identity;
}

/**
 * 3. `PreToolUse` handler
 * - Non-blocking (detached) POST to `/api/events`
 * - Inject `CLAUDE_CODE_SESSION_ID=<conversationId>` via `overwrite` when `run_command` runs `mods/claude-mod/dist/index.js`
 */
async function handlePreToolUse(input) {
  const claudeModDist = process.env.SANTA_CLAUDE_MOD_DIST || path.join(bootstrapRoot, 'dist');
  const session = resolveSession({ cwd: workspacePath(input) });
  const { cwd } = session;
  const conversationId = String(input?.conversationId || '').trim();
  const toolName = String(input?.toolCall?.name || 'unknown');
  const rawArgs = (input?.toolCall?.args && typeof input.toolCall.args === 'object') ? input.toolCall.args : {};

  if (!process.env.SANTA_PRETOOL_DECISION) {
    const role = input?.agentId || process.env.ANTIGRAVITY_SUBAGENT_ID ? 'subagent' : 'boss';
    const denial = checkSmartBossToolGuard(toolName, rawArgs, role, session, claudeModDist);
    if (denial) return denial;
  }
  let overwrite = null;
  if (toolName === 'run_command' && typeof rawArgs.CommandLine === 'string') {
    const injected = injectSessionIdIntoCommand(rawArgs.CommandLine, conversationId);
    if (injected) {
      overwrite = { CommandLine: injected };
    }
  }

  const effectiveArgs = overwrite ? { ...rawArgs, ...overwrite } : rawArgs;
  if (runtime?.publishFirstTurn) publishToolEvent('PreToolUse', input, cwd, toolName, effectiveArgs, '', claudeModDist);
  const decision = process.env.SANTA_PRETOOL_DECISION || 'allow';
  return overwrite ? { decision, overwrite } : { decision };
}

/**
 * 4. `PostToolUse` handler
 * - Reads tool output from `transcriptPath` (and `transcript_full.jsonl` when truncated)
 * - Maps `run_command` + transcript output into `attestationForToolCall()`
 * - Non-blocking (detached) POST to `/api/events` + Knowledge Gate `attest()`
 */
async function handlePostToolUse(input) {
  const { claudeModDist } = resolveSantaPaths();
  const cwd = resolveWorkspaceCwd(input);
  const toolName = String(input?.toolCall?.name || 'unknown');
  const rawArgs = (input?.toolCall?.args && typeof input.toolCall.args === 'object') ? input.toolCall.args : {};
  const direct = input?.toolResponse;
  const transcriptOutput = direct !== undefined && direct !== null && direct !== ''
    ? direct : extractToolOutputFromTranscript(input?.transcriptPath, input?.stepIdx, toolName);
  const { sessionId, agentId, role } = computeHookIdentity(input);

  let attestation = null;
  if (toolName === 'run_command') {
    try {
      const { attestationForToolCall } = require(path.join(claudeModDist, 'memory', 'attest.js'));
      attestation = attestationForToolCall({
        tool_name: toolName,
        tool_input: rawArgs,
        tool_response: transcriptOutput,
        ...(input?.agentType ? { agent_type: String(input.agentType) } : {}),
      }, role, agentId, sessionId);
    } catch { /* ignore attestation load errors */ }
  }

  publishToolEvent('PostToolUse', input, cwd, toolName, rawArgs, transcriptOutput, claudeModDist, attestation);
  return {};
}

/**
 * 5. `Stop` handler
 * - Runs `skill-sync` (including `~/.gemini/config/skills` via `SANTACLAUDE_SKILL_SOURCES`)
 * - Invokes `mods/claude-mod/hooks/hook-spool.sh` with translated snake_case Stop payload
 */
async function handleStop(input) {
  const { claudeModRoot, claudeModDist } = resolveSantaPaths();
  const cwd = resolveWorkspaceCwd(input);
  try { process.chdir(cwd); } catch { /* ignore */ }

  const conversationId = String(input?.conversationId || '').trim();

  // Mark turn closed so the next user message triggers `PreInvocation` enrichment
  if (conversationId) {
    const prev = readTurnState(conversationId) || {};
    writeTurnState(conversationId, {
      ...prev,
      turnOpen: false,
      closedByStop: true,
    });
  }

  // 1. Detached `skill-sync` with `~/.gemini/config/skills` in `SANTACLAUDE_SKILL_SOURCES`
  const skillSources = buildSkillSources();
  spawnDetached(
    process.execPath,
    [path.join(claudeModDist, 'index.js'), 'skill-sync'],
    {
      ...process.env,
      SANTACLAUDE_SKILL_SOURCES: skillSources,
    }
  );

  // 2. Local agent-bus `hook-spool.sh` (fast synchronous file append, no network)
  const spoolScript = path.join(claudeModRoot, 'hooks', 'hook-spool.sh');
  if (fs.existsSync(spoolScript)) {
    const spoolPayload = JSON.stringify({
      hook_event_name: 'Stop',
      session_id: conversationId || 'main',
      transcript_path: String(input?.transcriptPath || ''),
      cwd,
      stop_reason: String(input?.terminationReason || 'NO_TOOL_CALL'),
    });
    try {
      spawnSync('/bin/sh', [spoolScript], {
        input: spoolPayload,
        encoding: 'utf8',
        timeout: 2000,
        stdio: ['pipe', 'ignore', 'ignore'],
        env: {
          ...(runtime?.hookChildEnv?.() ?? { HOME: process.env.HOME, PATH: process.env.PATH }),
          SANTA_HOOK_V: '2',
          SANTA_HOOK_EVENT: 'Stop',
        },
      });
    } catch { /* never block Stop */ }
  }

  return { decision: 'allow' };
}

/**
 * Dispatch an Antigravity hook event by name.
 */
async function dispatchHook(eventName, input) {
  switch (eventName) {
    case 'SessionStart':
      return handleSessionStart(input);
    case 'PreInvocation':
      return handlePreInvocation(input);
    case 'PreToolUse':
      return handlePreToolUse(input);
    case 'PostToolUse':
      return promptCapabilities() ? handlePostToolUse(input) : {};
    case 'Stop':
      return promptCapabilities() ? handleStop(input) : { decision: 'allow' };
    default:
      return {};
  }
}

if (require.main === module) {
  const arg1 = process.argv[2] || '';
  if (arg1 === '--detached-worker') {
    readStdinJson(1500).then(runDetachedWorker)
      .catch(() => {})
      .finally(() => process.exit(0));
  } else {
    // stdout is the hook's JSON channel, including on Core's first-run config bootstrap.
    console.log = console.error;
    readStdinJson(1500)
      .then(input => dispatchHook(arg1, input))
      .then(output => {
        if (output === undefined) process.exit(0);
        // Leave stdin referenced until the detached job has flushed, not until its HTTP request finishes.
        process.stdout.write(`${JSON.stringify(output || {})}\n`, () => {
          if (arg1 !== 'PreToolUse' && arg1 !== 'PostToolUse') process.exit(0);
        });
      })
      .catch(err => {
        console.error(`SantaClaude ${arg1}: ${err.message}`);
        const fallback = arg1 === 'PreToolUse' || arg1 === 'Stop' ? { decision: 'allow' } : {};
        process.stdout.write(`${JSON.stringify(fallback)}\n`);
        process.exit(0);
      });
  }
}

module.exports = {
  resolveSantaPaths,
  buildSkillSources,
  resolveWorkspaceCwd,
  computeHookIdentity,
  injectSessionIdIntoCommand,
  extractToolOutputFromTranscript,
  cleanUserPrompt,
  isStartOfUserTurn,
  parseHumanRemember,
  handleSessionStart,
  handlePreInvocation,
  handlePreToolUse,
  handlePostToolUse,
  handleStop,
  dispatchHook,
};

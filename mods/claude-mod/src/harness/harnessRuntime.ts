import type { MailClaim } from '../hooks/agentMailHook';
import { createHash, randomUUID } from 'node:crypto';
import * as fs from 'node:fs';
import * as http from 'node:http';
import * as https from 'node:https';
import * as os from 'node:os';
import * as path from 'node:path';
import { santaworkHome } from '../supervisor/configBootstrap';
import { claimDirectory, dead } from '../supervisor/atomicDirectoryLock';
import { childEnv, redactField, redactWorkerSecrets } from '../supervisor/workerSecrets';
import { authHeaders, normalizeServerUrl, resolveAppConnection } from '../services/appConfig';

export function loadTemplate(name: 'prompts' | 'harnesses') {
  const { santaRoot } = resolveSantaPaths({ adapterDir: __dirname });
  const file = path.join(santaRoot, 'templates', `${name}.json`);
  const local = path.resolve(__dirname, '../../../../templates', `${name}.json`);
  return require(fs.existsSync(file) ? file : fs.existsSync(local) ? local : `../${name}.json`);
}

export function santaCommand(operation: 'code-index' | 'code-index-reference' | '' = '', entry = path.resolve(__dirname, '..', 'index.js')): string {
  if (operation === 'code-index-reference') return loadTemplate('prompts').codeIndexReference;
  const quote = (value: string) => `"${value.replace(/["\\$`]/g, '\\$&')}"`;
  return operation ? `${quote(process.execPath)} ${quote(entry)} ${operation}` : `node ${quote(entry)}`;
}

export const SAFE_SESSION_RE = /^[A-Za-z0-9._-]{1,128}$/;
const safeId = (id: string) => id.replace(/[^A-Za-z0-9._-]/g, '_').slice(0, 128) || 'main';

export function resolveSantaPaths({ adapterDir, env = process.env, home = env.HOME || os.homedir() }: {
  adapterDir?: string; env?: NodeJS.ProcessEnv; home?: string;
} = {}) {
  let santaRoot = env.SANTAWORK_ROOT || env.SANTACLAUDE_ROOT;
  if (!santaRoot && adapterDir) {
    let dir = path.resolve(adapterDir);
    try { dir = fs.realpathSync(dir); } catch { /* Not installed yet. */ }
    while (dir !== path.dirname(dir)) {
      if (fs.existsSync(path.join(dir, 'mods', 'claude-mod'))) { santaRoot = dir; break; }
      if (fs.existsSync(path.join(dir, 'claude-mod'))) {
        // Walking up from a sibling adapter reaches <repo>/mods before <repo>.
        santaRoot = path.basename(dir) === 'mods' && !fs.existsSync(path.join(dir, '.git')) ? path.dirname(dir) : dir;
        break;
      }
      if (fs.existsSync(path.join(dir, '.git'))) break;
      dir = path.dirname(dir);
    }
  }
  santaRoot = path.resolve(santaRoot || path.join(home, 'projects/SantaWork'));
  const current = path.join(santaRoot, 'mods', 'claude-mod');
  const legacy = path.join(santaRoot, 'claude-mod');
  const claudeModRoot = path.resolve(env.SANTA_CLAUDE_MOD_ROOT || (fs.existsSync(current) || !fs.existsSync(legacy) ? current : legacy));
  const claudeModDist = path.resolve(env.SANTA_CLAUDE_MOD_DIST || path.join(claudeModRoot, 'dist'));
  return { santaRoot, claudeModRoot, claudeModDist, santaCli: path.join(claudeModDist, 'index.js') };
}

export function buildSkillSources(extraDirs: string[], env: NodeJS.ProcessEnv = process.env): string {
  const dirs = [...extraDirs, ...(env.SANTACLAUDE_SKILL_SOURCES || '').split(':')];
  return [...new Set(dirs.map(dir => dir.trim()).filter(Boolean))].join(':');
}

/**
 * Expand a skill root from templates/harnesses.json: a leading ~ becomes the home directory and
 * ${VAR} / ${VAR:-default} read from env (shell `:-` semantics: an empty value uses the default;
 * the default may itself start with ~). An unknown variable expands to empty unless a default is
 * given, so `${CODEX_HOME:-~/.codex}/skills` works with and without the override set.
 */
export function expandSkillRoot(root: string, env: NodeJS.ProcessEnv = process.env): string {
  const home = env.HOME || os.homedir();
  const expanded = root.replace(/\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}/g, (_match, name, fallback) => {
    const value = env[name];
    return (typeof value === 'string' && value) ? value : (fallback !== undefined ? fallback : '');
  });
  if (expanded === '~') return home;
  if (expanded.startsWith('~/') || expanded.startsWith('~\\')) return path.join(home, expanded.slice(2));
  return expanded;
}

/**
 * Every harnesses.<id>.runtime.skillRoots entry from <santaRoot>/templates/harnesses.json, expanded
 * and de-duplicated. The skill-root Single Source of Truth: defaultSkillSources() unions this with
 * SantaClaude's own dir and SANTACLAUDE_SKILL_SOURCES. Empty when the file cannot be read or parsed.
 */
export function registrySkillRoots(env: NodeJS.ProcessEnv = process.env): string[] {
  try {
    const { santaRoot } = resolveSantaPaths({ env });
    const data = JSON.parse(fs.readFileSync(path.join(santaRoot, 'templates', 'harnesses.json'), 'utf8'));
    const roots: string[] = [];
    for (const profile of Object.values(data?.harnesses ?? {}) as any[]) {
      const declared = profile?.runtime?.skillRoots;
      if (!Array.isArray(declared)) continue;
      for (const root of declared) {
        if (typeof root !== 'string') continue;
        const expanded = expandSkillRoot(root, env);
        if (expanded && !roots.includes(expanded)) roots.push(expanded);
      }
    }
    return roots;
  } catch { return []; }
}

/**
 * The harness bundle's skill roots from <modDir>/santa.profile.json, expanded (same syntax as the
 * registry). modDir is the parent of adapterDir; when the profile is not there the walk continues
 * upward a little so nested adapters (pi's extensions/<name>/) still find the mod-root profile.
 * A present but invalid profile stops the walk. Returns [] when missing or invalid; never throws.
 */
export function modSkillRoots(adapterDir: string, env: NodeJS.ProcessEnv = process.env): string[] {
  try {
    let dir = path.dirname(path.resolve(adapterDir));
    for (let hops = 0; hops < 4 && dir !== path.dirname(dir); hops++) {
      let parsed: any;
      try { parsed = JSON.parse(fs.readFileSync(path.join(dir, 'santa.profile.json'), 'utf8')); }
      catch (err: any) {
        if (err?.code === 'ENOENT') { dir = path.dirname(dir); continue; }
        return []; // present but unreadable/invalid: never fall through to a neighbour's profile
      }
      const declared = parsed?.skillRoots;
      if (!Array.isArray(declared)) return [];
      const roots: string[] = [];
      for (const root of declared) {
        if (typeof root !== 'string') continue;
        const expanded = expandSkillRoot(root, env);
        if (expanded && !roots.includes(expanded)) roots.push(expanded);
      }
      return roots;
    }
  } catch { /* never throw: callers build hook env with this */ }
  return [];
}

export function computeHookIdentity({ rawSessionId, subagentId, subagentType, env = process.env }: {
  harness: string; rawSessionId?: string; subagentId?: string; subagentType?: string; env?: NodeJS.ProcessEnv;
}) {
  const raw = String(rawSessionId || 'main').trim() || 'main';
  const isSwarm = env.SANTA_SWARM === '1';
  const sessionId = (isSwarm && env.SANTA_PARENT_SESSION?.trim()) || raw;
  const suffix = isSwarm ? `:w-${(env.SANTA_TASK_ID || raw).slice(0, 8)}` : subagentId ? `:${String(subagentId).slice(0, 8)}` : '';
  const role = isSwarm ? 'swarm' : subagentId ? String(subagentType || 'subagent') : 'boss';
  return { sessionId, safeSid: safeId(sessionId), agentId: sessionId.slice(0, 8) + suffix, role, isSwarm };
}

export function hookChildEnv(base: NodeJS.ProcessEnv = process.env, attest = false): NodeJS.ProcessEnv {
  const env = childEnv(base);
  if (attest && base.SANTA_SWARM === '1' && base.SANTA_WORKER_MEMORY_TOKEN) {
    env.SANTA_WORKER_MEMORY_TOKEN = base.SANTA_WORKER_MEMORY_TOKEN;
  }
  return env;
}

export function buildRedactedEventPayload(opts: {
  eventType: string; harness: string; sessionId: string; agentId: string; role: string; cwd?: string; sourceApp?: string;
  model?: string; toolName?: string; toolInput?: unknown; toolOutput?: unknown; status?: string; maxChars?: number;
}) {
  const field = (value: unknown) => {
    let text: string;
    try {
      if (typeof value === 'string') text = redactWorkerSecrets(value);
      else text = JSON.stringify(value, (key, item) => {
        if (redactWorkerSecrets(key) !== key) throw new Error('credential in field name');
        return redactField(key, item);
      }) ?? '';
    } catch { text = '[unserializable]'; }
    return text.slice(0, Math.max(0, opts.maxChars ?? 4000));
  };
  const cwd = redactWorkerSecrets(opts.cwd || process.cwd());
  return { timestamp: Date.now() / 1000, harness: opts.harness, event_type: opts.eventType,
    cwd, source_app: redactWorkerSecrets(opts.sourceApp || path.basename(cwd)), session_id: opts.sessionId, agent_id: opts.agentId,
    role: opts.role, model: redactWorkerSecrets(opts.model || 'unknown'), tool_name: redactWorkerSecrets(opts.toolName || 'unknown'),
    tool_input: field(opts.toolInput), tool_output: field(opts.toolOutput), ...(opts.status && { status: opts.status }) };
}

type PostOptions = { port?: number; env?: NodeJS.ProcessEnv; timeoutMs?: number; unref?: boolean; serverUrl?: string; authToken?: string };

/** Best effort: even a trickling response cannot extend the wall-clock deadline. */
function dashboardRequest(route: string, method: 'GET' | 'POST', body: unknown, opts: PostOptions, readReply: boolean): Promise<Record<string, unknown> | null> {
  return new Promise(resolve => {
    let req: http.ClientRequest | undefined;
    try {
      const env = opts.env ?? process.env;
      const conn = opts.serverUrl ? { serverUrl: opts.serverUrl, authToken: opts.authToken || '', enabled: true }
        : opts.port ? { serverUrl: `http://127.0.0.1:${opts.port}`, authToken: resolveAppConnection(env).authToken, enabled: true }
        : resolveAppConnection(env);
      if (!conn.enabled) return resolve(null);
      const base = normalizeServerUrl(conn.serverUrl);
      if (!base) return resolve(null);
      const url = new URL(route, `${base}/`);
      const data = method === 'POST' ? JSON.stringify(body) : undefined;
      const headers: Record<string, string> = authHeaders(conn.authToken);
      if (data !== undefined) {
        headers['Content-Type'] = 'application/json';
        headers['Content-Length'] = String(Buffer.byteLength(data));
      }
      const client = url.protocol === 'https:' ? https : http;
      req = client.request({ hostname: url.hostname, port: url.port || (url.protocol === 'https:' ? 443 : 80),
        path: url.pathname + (url.search || ''), method, agent: false, headers }, res => {
        res.on('error', () => resolve(null));
        if (!readReply || !res.statusCode || res.statusCode < 200 || res.statusCode >= 300) { res.resume(); return; }
        let text = '';
        res.setEncoding('utf8');
        res.on('data', chunk => {
          text += chunk;
          if (text.length > 256 * 1024) req?.destroy();
        });
        res.on('end', () => {
          try { resolve(JSON.parse(text)); } catch { resolve(null); }
        });
      });
      const timer = setTimeout(() => req?.destroy(), opts.timeoutMs ?? 1500);
      if (opts.unref) { timer.unref(); req.once('socket', s => s.unref()); }
      req.once('close', () => { clearTimeout(timer); resolve(null); });
      req.on('error', () => resolve(null));
      req.end(data);
    } catch { req?.destroy(); resolve(null); }
  });
}

/** Status probes and session registration need a small reply; telemetry must only drain it. */
export function queryDashboardJson(route: string, body?: unknown, opts: PostOptions = {}) {
  return dashboardRequest(route, body === undefined ? 'GET' : 'POST', body, { timeoutMs: 800, ...opts }, true);
}

export async function postDashboardJson(route: string, body: unknown, opts: PostOptions = {}): Promise<void> {
  await dashboardRequest(route, 'POST', body, opts, false);
}

export function postAgentEnd(sessionId: string, agentId: string, reason = 'end', opts?: PostOptions) {
  return postDashboardJson('/api/agent/end', { session_id: sessionId, agent_id: agentId, reason }, opts);
}

export function sessionKey(purpose: string, harness: string, sessionId: string) {
  return createHash('sha256').update(`${purpose}\0${harness}\0${sessionId}`).digest('hex');
}

type FirstTurnOptions = { homeDir?: string; ttlMs?: number; token?: string; publisherPid?: number };

function changeFirstTurn(harness: string, sessionId: string, action: 'reserve' | 'publish' | 'renew' | 'complete' | 'release',
  token: string, { homeDir = process.env.HOME || os.homedir(), ttlMs = 30_000, publisherPid = process.pid }: FirstTurnOptions): boolean {
  if (!Number.isSafeInteger(publisherPid) || publisherPid <= 0 || typeof sessionId !== 'string' || !sessionId.trim() || !SAFE_SESSION_RE.test(harness) ||
      typeof token !== 'string' || !token || !Number.isSafeInteger(ttlMs) || ttlMs < 0) return false;
  const dir = path.join(santaworkHome(process.env, homeDir), 'sessions');
  const marker = path.join(dir, `${sessionKey('first-turn', harness, sessionId)}.seen`);
  const owner = { pid: process.pid, token: randomUUID() };
  try {
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    for (let i = 0; i < 100; i++) {
      const lock = claimDirectory(`${marker}.lock`, owner, old =>
        /^[a-f0-9-]{36}$/.test(old.token) ? { pid: old.pid, tombstone: old.token } : undefined);
      if (!('release' in lock)) {
        Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 5);
        continue;
      }
      try {
        const now = Date.now();
        if (fs.existsSync(marker)) {
          const raw = fs.readFileSync(marker, 'utf8');
          if (!raw) return false;
          const current = JSON.parse(raw);
          if (current.status === 'publishing') {
            if (action === 'reserve') {
              if (!dead(current.pid)) return false;
            } else if (current.token !== token || current.pid !== publisherPid ||
                       (action !== 'complete' && action !== 'release')) return false;
          } else {
            if (current.status !== 'reserved' || !Number.isSafeInteger(current.expiresAt)) return false;
            if (action === 'reserve' ? now < current.expiresAt : current.token !== token || now >= current.expiresAt) return false;
          }
        } else if (action !== 'reserve') return false;
        if (action === 'release') fs.unlinkSync(marker);
        else {
          const next = action === 'publish' ? { status: 'publishing', token, pid: publisherPid, publishingAt: now }
            : action !== 'complete' ? { status: 'reserved', token, reservedAt: now, expiresAt: now + ttlMs }
            : { status: 'completed', token, completedAt: now };
          const tmp = `${marker}.lock/next`;
          fs.writeFileSync(tmp, JSON.stringify(next), { mode: 0o600, flag: 'wx' });
          fs.renameSync(tmp, marker);
        }
        return true;
      } finally { lock.release(); }
    }
  } catch (err) { console.error('First context marker:', err); }
  return false;
}

export function reserveFirstTurn(harness: string, sessionId: string, opts: FirstTurnOptions = {}) {
  const token = opts.token ?? randomUUID();
  return changeFirstTurn(harness, sessionId, 'reserve', token, opts)
    ? { reserved: true as const, token } : { reserved: false as const };
}

export function renewFirstTurn(harness: string, sessionId: string, token: string, opts: FirstTurnOptions = {}) {
  return changeFirstTurn(harness, sessionId, 'renew', token, opts);
}

export function publishFirstTurn(harness: string, sessionId: string, token: string, opts: FirstTurnOptions = {}) {
  return changeFirstTurn(harness, sessionId, 'publish', token, opts);
}

export function completeFirstTurn(harness: string, sessionId: string, token: string, opts: FirstTurnOptions = {}) {
  const completed = changeFirstTurn(harness, sessionId, 'complete', token, opts);
  if (!completed) console.error(`SantaClaude ${harness}: first context completion failed (reservation lost)`);
  return completed;
}

export function releaseFirstTurn(harness: string, sessionId: string, token: string, opts: FirstTurnOptions = {}) {
  return changeFirstTurn(harness, sessionId, 'release', token, opts);
}

export function writeHookOutput(output: string) {
  return new Promise<void>((resolve, reject) => {
    process.stdout.once('error', reject);
    process.stdout.write(output + '\n', err => {
      if (err) return reject(err);
      process.stdout.off('error', reject);
      resolve();
    });
  });
}

export const HOOK_POLICY_CONTRACT_VERSION = 2;

export function promptCapabilities(runtime: Record<string, unknown>) {
  if (runtime.HOOK_POLICY_CONTRACT_VERSION !== HOOK_POLICY_CONTRACT_VERSION) return;
  if (!['sessionKey', 'firstTurnHook', 'reserveFirstTurn', 'renewFirstTurn', 'publishFirstTurn', 'completeFirstTurn', 'releaseFirstTurn']
    .every(name => typeof runtime[name] === 'function')) return;
  try {
    const mail: typeof import('../hooks/agentMailHook') = require('../hooks/agentMailHook');
    if ([mail.claimPendingMail, mail.acknowledgeMailClaim, mail.releaseMailClaim].every(fn => typeof fn === 'function')) return mail;
  } catch (err) { console.error('SantaClaude mail API:', err); }
}

type SessionPolicy = { mode: string; contextHash: string; text: string };

function policyUpdate(harness: string, sid: string, session: SessionPolicy) {
  const { mode, contextHash, text } = session;
  const dir = path.join(santaworkHome(), 'sessions');
  const file = path.join(dir, sessionKey('policy', harness, sid));
  let previous;
  try { previous = fs.readFileSync(file, 'utf8'); }
  catch (err: any) { if (err.code !== 'ENOENT') console.error('Session policy:', err); }
  if (previous === contextHash && sid.trim()) return;
  return {
    text: mode === 'bypass' && previous ? loadTemplate('prompts').bypassTransition : text,
    commit() {
      if (!sid.trim()) return;
      const tmp = `${file}.${randomUUID()}`;
      try {
        fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
        fs.writeFileSync(tmp, contextHash, { mode: 0o600, flag: 'wx' });
        fs.renameSync(tmp, file);
      } catch (err) {
        console.error('Session policy:', err);
        try { fs.rmSync(tmp, { force: true }); } catch {}
      }
    },
  };
}

export async function firstTurnHook<T>(harness: string, sessionId: string,
  build: (firstTurn: boolean, mail: string, policy: string) => Promise<T>, publish: boolean,
  opts: { mail?: typeof import('../hooks/agentMailHook'); owner?: string; skipFirst?: boolean; raw?: boolean; session?: SessionPolicy } = {}) {
  const claim = opts.skipFirst ? undefined : reserveFirstTurn(harness, sessionId, { token: opts.owner });
  let token = claim?.token;
  let handle: MailClaim | undefined;
  let writing = false;
  const beforeWrite = opts.owner || !publish ? renewFirstTurn : publishFirstTurn;
  try {
    if (publish) handle = opts.mail?.claimPendingMail({ session_id: sessionId });
    for (;;) {
      const update = opts.session ? policyUpdate(harness, sessionId, opts.session) : undefined;
      const output = await build(!!token, handle?.additionalContext || '', update?.text || '');
      const text = publish ? (opts.raw ? String(output) : JSON.stringify(output)) : '';
      if (token && !beforeWrite(harness, sessionId, token)) {
        console.error(`SantaClaude ${harness}: discarded stale first context`);
        token = undefined;
        continue;
      }
      if (publish) {
        if (!text) {
          if (token) releaseFirstTurn(harness, sessionId, token);
          if (handle) opts.mail!.releaseMailClaim(handle);
          return;
        }
        writing = true;
        await writeHookOutput(text);
        if (handle) opts.mail!.acknowledgeMailClaim(handle);
      }
      update?.commit();
      if (token && !opts.owner) completeFirstTurn(harness, sessionId, token);
      return publish ? undefined : output;
    }
  } catch (err) {
    if (token) {
      if (writing && !opts.owner && (err as NodeJS.ErrnoException)?.code !== 'EPIPE') completeFirstTurn(harness, sessionId, token);
      else releaseFirstTurn(harness, sessionId, token);
    }
    if (handle && !writing) opts.mail!.releaseMailClaim(handle);
    if (writing) { console.error(err); process.exit(1); }
    throw err;
  }
}

// Only recognize a Node invocation at the beginning of a simple shell command.
const INDEX_CALL = /^([ \t]*(?:env[ \t]+)?)(?:"(?:[^"\n]*\/)?node"|'(?:[^'\n]*\/)?node'|(?:[^\s;&|"']*\/)?node)[ \t]+(?:"(?:[^"\n]*\/)?(?:mods\/)?claude-mod\/dist\/index\.js"|'(?:[^'\n]*\/)?(?:mods\/)?claude-mod\/dist\/index\.js'|(?:[^\s;&|"']*\/)?(?:mods\/)?claude-mod\/dist\/index\.js)(?=\s|$)/;

export function injectSessionIntoSantaCommand(command: string, sessionId: string, envKey = 'CLAUDE_CODE_SESSION_ID'): string | null {
  if (typeof command !== 'string' || typeof sessionId !== 'string' || !SAFE_SESSION_RE.test(sessionId)
    || typeof envKey !== 'string' || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(envKey)
    || command.includes(`${envKey}=`)) return null;
  let start = true, quote = '';
  for (let i = 0; i < command.length; i++) {
    if (start) {
      const match = INDEX_CALL.exec(command.slice(i));
      if (match) {
        const offset = i + match[1].length;
        return `${command.slice(0, offset)}${envKey}=${sessionId} ${command.slice(offset)}`;
      }
      start = false;
    }
    const c = command[i];
    if (c === '\\' && quote !== "'") { i++; continue; }
    // Do not try to interpret substitutions, here-docs or comments as executable command lines.
    if (quote !== "'" && (c === '`' || command.startsWith('$(', i))) return null;
    if (quote) { if (c === quote) quote = ''; continue; }
    if (c === '"' || c === "'") quote = c;
    else if (c === '#' || command.startsWith('<<', i)) return null;
    else if (';&|\n'.includes(c)) start = true;
  }
  return null;
}

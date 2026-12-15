import * as fs from 'fs';
import * as path from 'path';
import { santaworkHome } from '../supervisor/configBootstrap';
import * as http from 'http';
import { loadTemplate } from '../harness/harnessRuntime';
import * as https from 'https';
import { authHeaders, resolveAppConnection } from './appConfig';

export interface AgentMailResponse {
  status: number;
  body: any;
  raw: string;
}

export class AgentMailError extends Error {
  constructor(message: string, readonly status?: number, readonly body?: any) {
    super(message);
    this.name = 'AgentMailError';
  }
}

const TIMEOUT_MS = 10_000;
// The dashboard waits up to 30 s on the post office for a purge (export fsyncs before delete). The CLI must outwait
// it, or it reports a failure while the purge is still running or already done.
const PURGE_TIMEOUT_MS = (() => {
  const override = Number(process.env.SANTA_AGENT_MAIL_PURGE_TIMEOUT_MS);
  return Number.isFinite(override) && override > 0 ? override : 45_000;
})();
// Transport errors raised before any byte of the request could have reached the dashboard.
const NOT_SENT_CODES = new Set(['ECONNREFUSED', 'ENOTFOUND', 'EAI_AGAIN']);
const KINDS = new Set<string>(loadTemplate('prompts').watcher.replyKinds);

function dashboardBaseUrl(): URL {
  const raw = process.env.SANTA_DASHBOARD_URL || resolveAppConnection().serverUrl;
  let url: URL;
  try { url = new URL(raw); }
  catch { throw new AgentMailError(`msg: invalid SANTA_DASHBOARD_URL: ${raw}`); }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new AgentMailError(`msg: unsupported dashboard protocol: ${url.protocol}`);
  }
  return url;
}

function endpoint(pathname: string, query?: Record<string, string | undefined>): URL {
  const base = dashboardBaseUrl();
  const prefix = base.pathname.replace(/\/$/, '');
  const url = new URL(`${prefix}/api/agents/${pathname.replace(/^\//, '')}`, base);
  for (const [key, value] of Object.entries(query || {})) if (value !== undefined && value !== '') url.searchParams.set(key, value);
  return url;
}

/**
 * Session identity from the environment, most trustworthy first:
 * - CLAUDE_CODE_SESSION_ID: Claude Code sets it for the tool subprocesses of the session that is RUNNING the
 *   command (svc_chat.child_env strips inherited CLAUDE_CODE_* variables, including this id).
 * - CLAUDE_SESSION_ID: the older / hook-provided name; it can be inherited from an outer launcher, so it only
 *   counts when Claude Code did not set the running one.
 * - Antigravity and Codex conversation IDs identify their own harness sessions.
 * - SANTA_PARENT_SESSION: takes precedence for a swarm worker acting for its boss; otherwise a fallback.
 * An explicit `--as` beats all of these (see identity()).
 */
export function cliSessionId(env: NodeJS.ProcessEnv = process.env): string | undefined {
  const value = env.SANTA_SWARM === '1' && env.SANTA_PARENT_SESSION ? env.SANTA_PARENT_SESSION :
    env.SANTA_CHAT_SID || env.CLAUDE_CODE_SESSION_ID || env.CLAUDE_SESSION_ID || env.ANTIGRAVITY_CONVERSATION_ID ||
    env.CODEX_THREAD_ID || env.CODEX_SESSION_ID || env.SANTA_PARENT_SESSION;
  return value ? value.trim().slice(0, 200) || undefined : undefined;
}

function replyToken(sid: string): string | undefined {
  if (process.env.SANTA_MAIL_TOKEN) return process.env.SANTA_MAIL_TOKEN;
  if (process.env.SANTA_SWARM === '1' || process.env.SANTA_CHAT_SID ||
      !/^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$/.test(sid) ||
      sid !== cliSessionId({ ...process.env, SANTA_PARENT_SESSION: undefined }) ||
      !['127.0.0.1', 'localhost', '[::1]'].includes(dashboardBaseUrl().hostname)) return;
  try {
    const file = path.join(santaworkHome(), 'agent-bus', 'sessions', `${sid}.reply`);
    const fd = fs.openSync(file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
    try {
      const st = fs.fstatSync(fd);
      if (!st.isFile() || st.size !== 64 || (st.mode & 0o077) || st.uid !== process.getuid?.()) return;
      const token = fs.readFileSync(fd, 'utf8');
      if (/^[0-9a-f]{64}$/.test(token)) return token;
    } finally { fs.closeSync(fd); }
  } catch { return; }
}

const HUMAN = 'dashboard-human';

/** `<host>/<sid>` for an identity that is a bare session id or already a full address on `host`. */
export function identityAddress(value: string, host: string): string {
  const index = value.indexOf('/');
  if (index < 0) return `${host}/${value}`;
  const owner = value.slice(0, index);
  const sid = value.slice(index + 1);
  if (!owner || !sid || sid.includes('/')) throw new AgentMailError(`msg: invalid session identity ${value}`);
  if (owner !== host) {
    throw new AgentMailError(`msg: identity ${value} belongs to host ${owner}; this dashboard is host ${host} and can only send as its own sessions`);
  }
  return value;
}

function sessionPart(address: string): string {
  return address.slice(address.indexOf('/') + 1);
}

function concrete(address: unknown): address is string {
  return typeof address === 'string' && address.includes('/') && !address.startsWith('host:');
}

/**
 * The other party of a thread for `mine` (a full `<host>/<sid>` address).
 * Sender side: root sender, newest requester and checkers -> newest non-ended recipient.
 * Recipient side: concrete `to`, opened session and workers -> root sender, requester, direct writer, human.
 * Never target a known-ended session or fan out to `host:<h>` after a recipient session existed.
 * Unknown parties remain errors rather than guesses.
 */
export function replyTarget(threadResult: any, mine: string): string {
  const summary = threadResult?.thread || {};
  const spawns: any[] = Array.isArray(threadResult?.spawns) ? threadResult.spawns : [];
  const origin = summary.from;
  if (typeof origin !== 'string' || !origin) throw new AgentMailError('msg: thread has no reply target');
  const byNewest = (a: any, b: any) => Number(b?.opened_at || b?.created_at || 0) - Number(a?.opened_at || a?.created_at || 0);
  const workers = spawns.filter(s => s?.spawn_kind !== 'checker' && concrete(s?.session)).sort(byNewest);
  const checkers = spawns.filter(s => s?.spawn_kind === 'checker' && concrete(s?.session)).map(s => s.session as string);
  const live = workers.filter(s => s.state === 'opened' || s.state === 'pending').map(s => s.session as string);
  const ended = new Set<string>(Array.isArray(summary.ended_parties) ? summary.ended_parties : []);
  const requester = concrete(summary.requester) ? summary.requester : origin;
  const allRecipients = [...live, summary.opened_session, ...workers.map(s => s.session as string), summary.to].filter(concrete);
  const recipients = allRecipients.filter(a => !ended.has(a));
  const senders = [origin, ...(requester !== origin ? [requester] : []), ...checkers];
  const noTarget = () => new AgentMailError(`msg: no live reply target on thread ${summary.thread || ''}`);
  if (senders.includes(mine)) {
    if (recipients.length) return recipients[0];
    if (!allRecipients.length && typeof summary.to === 'string' && summary.to.startsWith('host:')) return summary.to;
    throw noTarget();
  }
  const messages: any[] = Array.isArray(threadResult?.messages) ? threadResult.messages : [];
  const toMe = messages.filter(m => m?.to === mine && concrete(m?.from) && m.from !== mine && !String(m?.id || '').startsWith('peer:'));
  const writer = toMe.filter(m => !ended.has(m.from)).at(-1)?.from;
  if (allRecipients.includes(mine)) {
    if (!ended.has(origin)) return origin;
    if (!ended.has(requester)) return requester;
    if (writer) return writer;
    const human = `${requester.split('/')[0]}/${HUMAN}`;
    if (!ended.has(human)) return human;
    throw noTarget();
  }
  // Later directly addressed identities retain their existing writer-to-me routing.
  if (writer) return writer;
  if (toMe.length) throw noTarget();
  const recipient = recipients[0] || summary.to || '?';
  throw new AgentMailError(`msg: ${mine} is not a party of thread ${summary.thread || ''} (sender ${origin}, recipient ${recipient}); ` +
    'pass --as <your session id>');
}

export function normalizeRecipient(value: string): string {
  const trimmed = value.trim();
  if (!trimmed) throw new AgentMailError('msg: --to is required');
  return trimmed;
}

export function parseRefs(values: string[]): Record<string, string | string[]> {
  const refs: Record<string, string | string[]> = {};
  for (const value of values) {
    const index = value.indexOf('=');
    if (index <= 0 || index === value.length - 1) throw new AgentMailError(`msg: invalid --ref ${value}; use key=value`);
    const key = value.slice(0, index);
    const refValue = value.slice(index + 1);
    if (!['branch', 'sha', 'pipeline', 'url', 'paths', 'goal', 'milestone', 'parent_order', 'authority'].includes(key)) {
      throw new AgentMailError(`msg: invalid_ref_key: ${key}`);
    }
    if (key === 'paths') refs.paths = refValue.split(',').filter(Boolean);
    else refs[key] = refValue;
  }
  return refs;
}

export async function dashboardRequest(method: 'GET' | 'POST', pathname: string,
                                       opts: { query?: Record<string, string | undefined>; body?: any; timeoutMs?: number } = {}): Promise<AgentMailResponse> {
  const timeoutMs = opts.timeoutMs ?? TIMEOUT_MS;
  const url = endpoint(pathname, opts.query);
  const body = opts.body === undefined ? undefined : JSON.stringify(opts.body);
  const transport = url.protocol === 'https:' ? https : http;
  return new Promise((resolve, reject) => {
    let timedOut = false;
    const req = transport.request({
      protocol: url.protocol,
      hostname: url.hostname,
      port: url.port || undefined,
      path: `${url.pathname}${url.search}`,
      method,
      timeout: timeoutMs,
      headers: { ...authHeaders(resolveAppConnection().authToken),
        ...(body ? { ...(opts.body?.confirmed_action && process.stdin.isTTY ? { 'X-Santa-Human-Confirmation': opts.body.confirmed_action } : {}), 'Content-Type': 'application/json', 'Content-Length': String(Buffer.byteLength(body)) } : {}) },
    }, res => {
      let raw = '';
      res.setEncoding('utf8');
      res.on('data', chunk => { raw += chunk; });
      res.on('end', () => {
        let parsed: any = null;
        try { parsed = raw ? JSON.parse(raw) : {}; } catch { parsed = null; }
        resolve({ status: res.statusCode || 0, body: parsed, raw });
      });
    });
    req.on('timeout', () => { timedOut = true; req.destroy(new Error(`timed out after ${Math.round(timeoutMs / 1000)} s`)); });
    req.on('error', error => reject(new AgentMailError(`msg: dashboard unavailable (${error.message})`, undefined,
      { transport_error: timedOut ? 'timeout' : ((error as any).code || 'error') })));
    if (body) req.write(body);
    req.end();
  });
}

function errorText(response: AgentMailResponse): string {
  if (response.status === 503 && response.body?.configured === false) return 'msg: agent bus is off';
  if (response.status === 409) {
    const error = response.body?.error || response.body?.reason;
    const candidates = Array.isArray(response.body?.candidates) ? `: ${response.body.candidates.map((c: any) => c.address || c.name || String(c)).join(', ')}` : '';
    return `msg: request conflicted${error ? ` (${error})` : ''}${candidates}`;
  }
  const detail = response.body?.error || response.body?.detail || response.raw.slice(0, 300) || 'unknown error';
  return `msg: dashboard returned HTTP ${response.status}: ${detail}`;
}

export async function requireDashboard(method: 'GET' | 'POST', pathname: string,
                                       opts: { query?: Record<string, string | undefined>; body?: any; timeoutMs?: number } = {}): Promise<any> {
  const response = await dashboardRequest(method, pathname, opts);
  if (response.status < 200 || response.status >= 300) throw new AgentMailError(errorText(response), response.status, response.body);
  return response.body;
}

// A failed purge request does not mean nothing was purged: a timeout or a dropped connection can happen after the
// post office already exported and deleted. Only errors raised before the request was sent are safe to call "no purge".
function purgeOutcomeError(error: unknown): unknown {
  if (!(error instanceof AgentMailError)) return error;
  const unknown = error.status === 504 || error.body?.error === 'purge_outcome_unknown' ||
    (error.status === undefined && error.body?.transport_error && !NOT_SENT_CODES.has(error.body.transport_error));
  if (!unknown) return error;
  return new AgentMailError('msg: purge outcome UNKNOWN: the request failed or timed out after it may have been sent, ' +
    'so threads may already be purged. Do not assume nothing happened; check `msg threads` or the hub purged/ directory ' +
    'before retrying.' + ` (${error.message})`, error.status, error.body);
}

interface ParsedArgs {
  flags: Map<string, string[]>;
  positional: string[];
}

function parseArgs(args: string[]): ParsedArgs {
  const flags = new Map<string, string[]>();
  const positional: string[] = [];
  for (let index = 0; index < args.length; index++) {
    const value = args[index];
    if (!value.startsWith('--')) { positional.push(value); continue; }
    const key = value.slice(2);
    if (!key) throw new AgentMailError('msg: invalid option');
    if (key === 'json' || key === 'unread' || key === 'all' || key === 'stale' || key === 'dry-run' || key === 'confirm') {
      flags.set(key, ['true']);
      continue;
    }
    const next = args[++index];
    if (!next || next.startsWith('--')) throw new AgentMailError(`msg: --${key} needs a value`);
    const previous = flags.get(key) || [];
    previous.push(next);
    flags.set(key, previous);
  }
  return { flags, positional };
}

function one(parsed: ParsedArgs, flag: string): string | undefined {
  const values = parsed.flags.get(flag);
  if (values && values.length > 1) throw new AgentMailError(`msg: --${flag} may only appear once`);
  return values?.[0];
}

function identity(parsed: ParsedArgs): string | undefined {
  // Explicit --as wins: the watcher's reply footer passes it, and a launcher's inherited env must never
  // override what the caller said. Then the running session's env (cliSessionId); else anonymous.
  const explicit = one(parsed, 'as')?.trim();
  return explicit || cliSessionId();
}

let cachedHost: string | undefined;
async function localHost(): Promise<string> {
  if (cachedHost) return cachedHost;
  const status = await requireDashboard('GET', 'status');
  if (typeof status?.host !== 'string' || !status.host) throw new AgentMailError('msg: dashboard did not report its host');
  cachedHost = status.host;
  return status.host;
}

/** Full `<host>/<sid>` of the caller (`<host>/anonymous` without an identity). */
async function myAddress(parsed: ParsedArgs): Promise<string> {
  return identityAddress(identity(parsed) || 'anonymous', await localHost());
}

/** The bare session id the dashboard expects in from_session_id / as_session_id (validated against its host). */
async function mySessionId(parsed: ParsedArgs): Promise<string | undefined> {
  const value = identity(parsed);
  if (!value) return undefined;
  const sid = value.includes('/') ? sessionPart(identityAddress(value, await localHost())) : value;
  return sid === HUMAN ? undefined : sid;
}

function messageLabel(message: any): string {
  const revision = Number(message?.revision || 1);
  if (revision <= 1) return '';
  const updated = message?.updated_at ? new Date(Number(message.updated_at) * 1000).toLocaleString() : 'unknown time';
  return ` · updated ${revision}x, last ${updated}`;
}

function messageLine(message: any): string {
  const kind = message?.kind || 'note';
  // Automatic peer events render quietly; authored progress/note stays normal mail.
  if (message?.kind_class === 'peer') return `  · peer ${kind} ${message?.from || '?'}${messageLabel(message)}`;
  const state = message?.receipt?.state || message?.state || message?.status || 'accepted';
  const warning = message?.receipt?.delivery_warning;
  const receipt = warning?.code === 'confirmation_overdue'
    ? ` (delivery unconfirmed for at least ${warning.threshold_s}s; letter ${message.id})`
    : message?.receipt?.reason ? ` (${message.receipt.reason})` : '';
  const subject = message?.subject ? ` — ${message.subject}` : '';
  return `[${kind}] ${message?.from || '?'} → ${message?.to || '?'} · ${state}${receipt}${subject}${messageLabel(message)}`;
}

function print(value: any, json: boolean): void {
  if (json) { console.log(JSON.stringify(value)); return; }
  if (Array.isArray(value)) {
    if (!value.length) console.log('(none)');
    else value.forEach(item => console.log(messageLine(item)));
    return;
  }
  console.log(typeof value === 'string' ? value : JSON.stringify(value));
}

function usage(): string {
  return `usage: msg send --to <host:<host>|host/session|name> --project <project> [--subject <subject>] [--ref key=value] [--as <session>] <text>\n` +
    `       msg reply <thread> [--in-reply-to <letter-id>] [--kind ${[...KINDS].join('|')}] [--ref key=value] [--as <session>] <text>\n` +
    `         --ref accepts branch, sha, pipeline, url, or paths (comma-separated).\n` +
    `         (started = lifecycle milestone: identical unread payload dedups and bumps revision, delivered promptly outside the 60s peer rate gate; only the watcher submits checker notes)\n` +
    `       msg inbox [--unread] [--all] [--json] [--as <session>]\n` +
    `       msg read <thread> [--json] [--as <session>]\n` +
    `       msg reopen <thread> [--json] [--note <text>] [text]\n` +
    `         (recipient_gone threads only: re-sends as dashboard-human; no text = PO digest; --note prepends up to 2000 characters)\n` +
    `       msg purge (<thread>... | --stale) [--min-age-hours <n>] [--protect <thread>]... [--dry-run | --confirm] [--json]\n` +
    `         (human terminal only: dry-run by default; after reviewing, --confirm exports and deletes terminal threads)\n` +
    `       msg threads [--project <project>] [--json]\n` +
    `       msg sessions [--host <host>] [--role <role>] [--all] [--json]\n` +
    `       msg status [--json]\n` +
    `       msg watch|unwatch <address> [--as <session>]`;
}

function textFrom(parsed: ParsedArgs, start = 0): string {
  const text = parsed.positional.slice(start).join(' ').trim();
  if (!text) throw new AgentMailError('msg: message text is required');
  if (text.length > 64000) throw new AgentMailError('msg: message text exceeds 64000 characters');
  return text;
}

function renderThread(result: any): string {
  const summary = result?.thread || {};
  const messages = Array.isArray(result?.messages) ? result.messages : [];
  return [`${summary.thread || summary.id || 'thread'} · ${summary.status || 'requested'} · ${summary.from || '?'} → ${summary.to || '?'}`,
    ...messages.map((message: any) => `${messageLine(message)}\n  ${String(message?.text || '').replace(/\n/g, '\n  ')}`)].join('\n');
}

export async function runAgentMail(args: string[]): Promise<number> {
  const subcommand = args[0];
  if (!subcommand || subcommand === '--help' || subcommand === 'help') { console.log(usage()); return 0; }
  try {
    const parsed = parseArgs(args.slice(1));
    const json = parsed.flags.has('json');
    const refs = parseRefs(parsed.flags.get('ref') || []);
    if (subcommand === 'send') {
      const to = one(parsed, 'to');
      const project = one(parsed, 'project');
      if (!to || !project) throw new AgentMailError('msg: send requires --to and --project');
      const text = textFrom(parsed);
      const subject = one(parsed, 'subject');
      if (subject && subject.length > 120) throw new AgentMailError('msg: subject exceeds 120 characters');
      const sid = await mySessionId(parsed);
      const result = await requireDashboard('POST', 'messages', { body: {
        ...(sid ? { from_session_id: sid } : {}), to: normalizeRecipient(to), kind: 'request', project, ...(subject ? { subject } : {}), text,
        ...(Object.keys(refs).length ? { refs } : {}),
      } });
      print(json ? result : `sent request · thread ${result.thread} · ${result.queued ? 'queued' : 'accepted'} · receipt ${result.id}`, json);
      return 0;
    }
    if (subcommand === 'reply') {
      const thread = parsed.positional[0];
      if (!thread) throw new AgentMailError('msg: reply requires a thread');
      const kind = one(parsed, 'kind') || 'progress';
      if (!KINDS.has(kind)) throw new AgentMailError(`msg: invalid reply kind ${kind}`);
      const text = textFrom(parsed, 1);
      const threadResult = await requireDashboard('GET', 'thread', { query: { thread } });
      const summary = threadResult?.thread || {};
      // Compare full addresses: the thread stores `<host>/<sid>` and `host:<h>`, never a bare session id.
      const mine = await myAddress(parsed);
      const mid = one(parsed, 'in-reply-to');
      const source = mid && threadResult.messages?.find((m: any) => m.id === mid);
      if (mid && (!source || !concrete(source.from) || (source.to !== mine && source.opened_session !== mine
          && !threadResult.spawns?.some((s: any) => s.session === mine && s.spawn_kind === 'worker'
            && (s.state === 'opened' || (s.state === 'pending' && s.opening))
            && (s.letter_ids?.includes(mid) || s.letter_id === mid))))) throw new AgentMailError('msg: not the recipient of this letter');
      const other = source ? source.from : replyTarget(threadResult, mine);
      const sid = sessionPart(mine);
      const result = await requireDashboard('POST', 'messages', { body: {
        ...(sid !== HUMAN && sid !== 'anonymous' ? { from_session_id: sid } : {}), to: other, kind, thread, text,
        ...(Object.keys(refs).length ? { refs } : {}),
        ...(summary.project ? { project: summary.project } : {}),
      } });
      print(json ? result : `sent ${kind} · thread ${result.thread || thread} · ${result.queued ? 'queued' : 'accepted'} · receipt ${result.id}`, json);
      return 0;
    }
    if (subcommand === 'inbox') {
      const agent = parsed.flags.has('all') ? 'all-local' : await myAddress(parsed);
      const result = await requireDashboard('GET', 'inbox', { query: { agent, unread: parsed.flags.has('unread') ? '1' : undefined } });
      print(json ? result : (result.messages || []), json);
      if (!json && result.stale) console.log('warning: stale cached inbox');
      return 0;
    }
    if (subcommand === 'read') {
      const thread = parsed.positional[0];
      if (!thread) throw new AgentMailError('msg: read requires a thread');
      const current = await requireDashboard('GET', 'thread', { query: { thread } });
      // Without an identity the reader acknowledges everything it printed (as before); with one, only the
      // letters addressed to it — directly or as the session a `host:<h>` request opened.
      const mine = identity(parsed) ? await myAddress(parsed) : undefined;
      const unread = (current.messages || []).filter((message: any) => !message.read_at && !message.queued &&
        (!mine || message.to === mine || message.opened_session === mine));
      const ids = unread.map((message: any) => message.id);
      // Acknowledge exactly the revision printed below: if the sender replaced the body after this fetch, the
      // post office keeps the replacement unread instead of marking a body nobody saw as read.
      const revisions = Object.fromEntries(unread.map((message: any) => [message.id, Number(message.revision || 1)]));
      const routes = Object.fromEntries(unread.map((m: any) => [m.id, { recipient: m.to, route_version: m.route_version || 1,
        body_rev: m.body_rev || m.revision || 1, reply_counterparty: m.from }]));
      if (ids.length) await requireDashboard('POST', 'read', { body: { ids, revisions, routes } });
      print(json ? current : renderThread(current), json);
      if (!json && current.stale) console.log('warning: stale cached thread');
      return 0;
    }
    if (subcommand === 'reopen') {
      const thread = parsed.positional[0];
      if (!thread) throw new AgentMailError('msg: reopen requires a thread');
      const text = parsed.positional.slice(1).join(' ').trim();
      if (text.length > 64000) throw new AgentMailError('msg: message text exceeds 64000 characters');
      const note = one(parsed, 'note');
      if (note && note.length > 4000) throw new AgentMailError('msg: note exceeds 4000 characters');
      const result = await requireDashboard('POST', 'threads/reopen', { timeoutMs: 45_000, body: {
        thread, by: HUMAN, confirmed_action: 'reopen',
        ...(text ? { text } : {}), ...(note ? { note } : {}),
      } });
      const status = result?.queued ? 'queued' : (result?.thread?.status || 'requested');
      print(json ? result : `reopened · thread ${result?.thread?.thread || thread} · ${status}${result?.id ? ` · receipt ${result.id}` : ''}`, json);
      return 0;
    }
    if (subcommand === 'purge') {
      const stale = parsed.flags.has('stale');
      const threads = [...new Set([...parsed.positional, ...(parsed.flags.get('thread') || [])])];
      if (stale === (threads.length > 0)) throw new AgentMailError('msg: purge needs either thread ids or --stale, not both');
      const ageText = one(parsed, 'min-age-hours');
      let minAge: number | undefined;
      if (ageText !== undefined) {
        minAge = Number(ageText);
        if (!ageText.trim() || !Number.isFinite(minAge) || minAge < 0) throw new AgentMailError(`msg: invalid --min-age-hours ${ageText}`);
      }
      const protect = [...new Set(parsed.flags.get('protect') || [])];
      const dryRun = !parsed.flags.has('confirm') || parsed.flags.has('dry-run');
      let result: any;
      try {
        result = await requireDashboard('POST', 'threads/purge', { timeoutMs: PURGE_TIMEOUT_MS, body: {
          ...(stale ? { stale: true } : { threads }), by: HUMAN, dry_run: dryRun, ...(dryRun ? {} : { confirmed_action: 'purge' }),
          ...(protect.length ? { protect } : {}), ...(minAge !== undefined ? { min_age_hours: minAge } : {}),
        } });
      } catch (error) {
        throw dryRun ? error : purgeOutcomeError(error);
      }
      if (json) { print(result, true); return 0; }
      const purged: any[] = Array.isArray(result?.purged) ? result.purged : [];
      const skipped: any[] = Array.isArray(result?.skipped) ? result.skipped : [];
      console.log(`${dryRun ? 'would purge' : 'purged'} ${purged.length} · skipped ${skipped.length}${result?.export_path ? ` · export ${result.export_path}` : ''}`);
      purged.forEach(item => console.log(`  - ${item?.thread || item}${item?.status ? ` · ${item.status}` : ''}`));
      skipped.forEach(item => console.log(`  ! ${item?.thread || item} · ${item?.reason || 'skipped'}`));
      return 0;
    }
    if (subcommand === 'threads') {
      const result = await requireDashboard('GET', 'threads', { query: { project: one(parsed, 'project') } });
      if (json) print(result, true);
      else {
        const rows = result.threads || [];
        if (!rows.length) console.log('(none)');
        for (const row of rows) {
          if (!row.thread) { console.log(messageLine(row)); continue; } // older list shape
          const attention = row.delivery_attention;
          console.log(`${row.thread} · ${row.status} · ${row.from} → ${row.to}${row.subject ? ` — ${row.subject}` : ''}` +
            (row.receipt_state ? ` · ${row.receipt_state}` : '') + (attention ?
              ` · ${attention.count} need delivery attention: ${attention.id} (${attention.code})` : '') + messageLabel(row));
        }
        if (result.stale) console.log('warning: stale cached threads');
      }
      return 0;
    }
    if (subcommand === 'sessions') {
      const result = await requireDashboard('GET', 'sessions', { query: { host: one(parsed, 'host'), role: one(parsed, 'role'), active: parsed.flags.has('all') ? undefined : '1' } });
      if (json) print(result, true);
      else {
        const rows = Array.isArray(result.sessions) ? result.sessions : [];
        if (!rows.length) console.log('(none)');
        for (const row of rows) console.log(`${row.name || row.title || row.session_id} · ${row.session_id} · ${row.host || '?'} · ${row.project || '-'} · ${row.state || row.status || 'idle'}`);
        if (result.stale) console.log('warning: stale cached sessions');
      }
      return 0;
    }
    if (subcommand === 'status') {
      const result = await requireDashboard('GET', 'status');
      const errors = loadTemplate('prompts').mailErrors;
      const ready = result.authenticated_mail === true && result.delivery_ready === true && result.mail_error == null;
      const reason = Object.values(errors).includes(result.mail_error) ? result.mail_error : errors.unknown;
      if (json) print(result, true);
      else console.log(`agent bus ${result.enabled ? 'on' : 'off'} · host ${result.host || '-'} · post office ${result.po_reachable ? 'reachable' : 'unreachable'} · outbox ${result.outbox_depth ?? 0}` +
        ` · authenticated_mail: ${ready} · delivery_ready: ${ready}` +
        (ready ? '' : ` · mail_error: ${reason}`) +
        (result.watcher?.unconfirmed_letters != null ? ` · local unconfirmed letters ${result.watcher.unconfirmed_letters}` : '') +
        ' · check msg threads for delivery warnings');
      return 0;
    }
    if (subcommand === 'watch' || subcommand === 'unwatch') {
      const address = parsed.positional[0];
      if (!address) throw new AgentMailError(`msg: ${subcommand} requires an address`);
      const sid = await mySessionId(parsed);
      const result = await requireDashboard('POST', subcommand, { body: { address, ...(sid ? { as_session_id: sid } : {}) } });
      print(json ? result : `${subcommand === 'watch' ? 'watching' : 'unwatched'} ${address}`, json);
      return 0;
    }
    throw new AgentMailError(usage());
  } catch (error: any) {
    const message = error instanceof Error ? error.message : String(error);
    console.error(message);
    return error instanceof AgentMailError && (error.status === 503 && error.body?.configured === false || message === 'msg: agent bus is off') ? 3 : 1;
  }
}

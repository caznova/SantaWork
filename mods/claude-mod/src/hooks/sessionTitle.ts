import * as fs from 'fs';
import * as path from 'path';
import { santaworkHome } from '../supervisor/configBootstrap';
import { sessionKey } from '../harness/harnessRuntime';
import { detectHarness } from '../memory/memoryContext';
import { authHeaders, normalizeServerUrl, resolveAppConnection } from '../services/appConfig';

/**
 * Daily-numbered session titles: "<n>:<title>" in the Claude Code session list.
 *
 * The number comes from the dashboard's session registry (atomic, restarts every local day).
 * Claude Code never passes the auto-generated title to hooks, but Desktop writes it into the
 * transcript as {"type":"custom-title","customTitle":...}; we read the latest one and prefix it.
 * Setting sessionTitle is documented for SessionStart (startup/resume/fork) and UserPromptSubmit.
 */

const TAIL_BYTES = 512 * 1024;
const NUM_PREFIX = /^\s*\d+\s*:\s*/;
const MAX_TITLE = 80;

export interface SessionReg { n: number; day: string; title: string | null; label: string }

export function registerSession(sessionId: string, opts: { title?: string; renew?: boolean } = {}, timeoutMs = 800): Promise<SessionReg | null> {
  return new Promise(resolve => {
    const conn = resolveAppConnection();
    const base = normalizeServerUrl(conn.serverUrl) || 'http://127.0.0.1:19898';
    const url = new URL(`${base}/api/session/register`);
    const mod = url.protocol === 'https:' ? require('https') : require('http');
    const body = JSON.stringify({ session_id: sessionId, harness: detectHarness(process.env), title: opts.title || null, renew: !!opts.renew });
    const req = mod.request(url, {
      method: 'POST', timeout: timeoutMs,
      headers: { 'Content-Type': 'application/json', 'Content-Length': String(Buffer.byteLength(body)), ...authHeaders(conn.authToken) },
    }, (res: any) => {
      let raw = '';
      res.setEncoding('utf8'); // decode as one UTF-8 stream; per-chunk concat corrupts split multi-byte chars
      res.on('data', (c: string) => { raw += c; });
      res.on('end', () => { try { const j = JSON.parse(raw); resolve(typeof j.n === 'number' ? j : null); } catch { resolve(null); } });
    });
    req.on('error', () => resolve(null));        // dashboard down → no prefix this turn, never block the prompt
    req.on('timeout', () => { req.destroy(); resolve(null); });
    req.write(body);
    req.end();
  });
}

/** Prefer the latest Claude custom title; otherwise look for the first agy prompt at the start. */
export function readTranscriptTitle(transcriptPath?: string): string | null {
  if (!transcriptPath) return null;
  let fd: number | null = null;
  try {
    fd = fs.openSync(transcriptPath, 'r');
    const size = fs.fstatSync(fd).size;
    const len = Math.min(size, TAIL_BYTES);
    const buf = Buffer.alloc(len);
    fs.readSync(fd, buf, 0, len, size - len);
    let title: string | null = null;
    for (const line of buf.toString('utf8').split('\n')) {
      if (!line.includes('"custom-title"')) continue;
      try { title = JSON.parse(line).customTitle || title; } catch { /* partial first line */ }
    }
    if (title) return title;
    if (size > len) fs.readSync(fd, buf, 0, len, 0); // the first prompt, not the first prompt in the tail
    for (const line of buf.toString('utf8').split('\n')) {
      if (!line.includes('"USER_INPUT"') && !line.includes('"USER_EXPLICIT"')) continue;
      try {
        const step = JSON.parse(line);
        if ((step.type !== 'USER_INPUT' && step.source !== 'USER_EXPLICIT') || typeof step.content !== 'string') continue;
        const text = step.content.replace(/<ADDITIONAL_METADATA>[\s\S]*?(?:<\/ADDITIONAL_METADATA>|$)/g, '');
        const prompt = (text.match(/<USER_REQUEST>([\s\S]*?)<\/USER_REQUEST>/)?.[1] ?? text).trim();
        if (prompt) return prompt;
      } catch { /* partial line */ }
    }
    return null;
  } catch {
    return null;
  } finally {
    if (fd !== null) try { fs.closeSync(fd); } catch { /* ignore */ }
  }
}

/**
 * Pure decision: the sessionTitle to emit, or null to leave the title alone.
 * - already "<n>:..." for today's n → null (idempotent, no churn every turn)
 * - has a title (auto or user-renamed, possibly with a stale number) → "<n>:<title>"
 * - no title yet on the first turn → null, so Desktop can still generate one
 * - no title by a later turn → "<n>:<first prompt>"
 */
export function decideTitle(n: number, current: string | null, firstTurn: boolean, firstPrompt: string | null): string | null {
  if (current && current.startsWith(`${n}:`)) return null;
  const base = current ? current.replace(NUM_PREFIX, '') : (firstTurn ? null : firstPrompt);
  const clean = (base || '').replace(/\s+/g, ' ').trim();
  return clean ? `${n}:${clean}`.slice(0, MAX_TITLE) : null;
}

function firstPromptFile(sessionId: string): string {
  return path.join(santaworkHome(), 'sessions', `${sessionKey('first-prompt', detectHarness(), sessionId)}.first`);
}

export function rememberFirstPrompt(sessionId: string, prompt: string): void {
  if (!sessionId.trim()) return;
  try { fs.mkdirSync(path.dirname(firstPromptFile(sessionId)), { recursive: true }); fs.writeFileSync(firstPromptFile(sessionId), prompt.slice(0, 200), { flag: 'wx' }); } catch { /* exists */ }
}

function loadFirstPrompt(sessionId: string): string | null {
  try { return fs.readFileSync(firstPromptFile(sessionId), 'utf8'); } catch { return null; }
}

/** Title to set from a UserPromptSubmit payload, or null. */
export async function titleForPrompt(payload: any, firstTurn: boolean): Promise<string | null> {
  const sid = String(payload?.session_id || '');
  if (!sid || process.env.SANTA_SWARM === '1') return null;  // swarm workers are not user sessions: no number, no title
  const reg = await registerSession(sid);
  if (!reg) return null;
  return decideTitle(reg.n, readTranscriptTitle(payload.transcript_path), firstTurn, loadFirstPrompt(sid));
}

/** Title to set from a SessionStart payload (only custom titles are visible here), or null. */
export async function titleForSessionStart(payload: any): Promise<string | null> {
  const sid = String(payload?.session_id || '');
  if (!sid || process.env.SANTA_SWARM === '1') return null;
  const reg = await registerSession(sid, { renew: payload?.source === 'resume' });
  if (!reg) return null;
  const current = payload?.session_title || readTranscriptTitle(payload?.transcript_path);
  return current ? decideTitle(reg.n, current, true, null) : null;
}

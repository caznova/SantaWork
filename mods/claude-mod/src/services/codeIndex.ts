import * as fs from 'fs';
import * as http from 'http';
import * as https from 'https';
import * as path from 'path';
import { santaworkHome } from '../supervisor/configBootstrap';
import { loadTemplate } from '../harness/harnessRuntime';
import { projectIdFor } from '../memory/memoryContext';
import { authHeaders, normalizeServerUrl, resolveAppConnection } from './appConfig';

export interface CodeIndexTarget {
  serverUrl: string;
  projectId: string;
  worktreeId: string;
}

/** An explicit host identity keeps shared project ids separate across machines. */
export function hostCodeIndexWorktreeId(home?: string, env: NodeJS.ProcessEnv = process.env): string | null {
  try {
    const host = JSON.parse(fs.readFileSync(path.join(santaworkHome(env, home), 'code-index', 'host.json'), 'utf8'));
    return typeof host.worktree_id === 'string' && host.worktree_id ? host.worktree_id : null;
  } catch { return null; }
}

/** A linked worktree uses the watcher of its main checkout. */
export function codeIndexTarget(cwd: string, home: string | undefined = undefined, env: NodeJS.ProcessEnv = process.env): CodeIndexTarget | null {
  const pid = projectIdFor(cwd);
  // Swarm task worktrees are throwaway (.worktrees/task_*): their id must never reach the
  // index server, whose resolve() auto-registers any id it has not seen. projectIdFor already
  // maps a linked worktree to its main repo; this also covers a repo actually named task_*.
  if (!pid || pid.startsWith('task_')) return null;
  const stateDir = santaworkHome(env, home);
  try {
    const config = JSON.parse(fs.readFileSync(path.join(stateDir, 'code-index', `${pid}.json`), 'utf8'));
    if (normalizeServerUrl(config?.server_url) && typeof config.project_id === 'string' && config.project_id &&
        typeof config.worktree_id === 'string' && config.worktree_id) {
      return { serverUrl: config.server_url, projectId: config.project_id,
               worktreeId: hostCodeIndexWorktreeId(home, env) || config.worktree_id };
    }
  } catch { /* no readable registration */ }
  // Use the built-in watcher when the project is registered locally or the operator opted in.
  const conn = resolveAppConnection(env, home);
  if (!conn.enabled) return null;
  if (env.SANTAWORK_AUTO_CODE_INDEX !== '1' && !['env', 'user', 'shared'].includes(conn.source)) {
    try {
      const watcher = JSON.parse(fs.readFileSync(path.join(stateDir, 'central', 'codeindex_watcher.json'), 'utf8'));
      if (!Array.isArray(watcher?.folders) || !watcher.folders.some((folder: any) => folder?.project_id === pid)) return null;
    } catch { return null; }
  }
  return { serverUrl: `${conn.serverUrl}/api/central/code-index`, projectId: pid,
           worktreeId: hostCodeIndexWorktreeId(home, env) || 'main' };
}

export function codeIndexQueryToken(env: NodeJS.ProcessEnv = process.env, home?: string): string {
  if (env.SANTA_CODE_INDEX_TOKEN) return env.SANTA_CODE_INDEX_TOKEN;
  try { return fs.readFileSync(path.join(santaworkHome(env, home), 'code-index', 'query.token'), 'utf8').trim(); }
  catch { return ''; }
}

/** POST-only JSON-RPC (this server does not implement MCP streamable HTTP). */
export function codeIndexCall(serverUrl: string, token: string, tool: string, args: Record<string, unknown>, timeoutMs = 10000)
    : Promise<{ ok: boolean; text: string }> {
  return new Promise(resolve => {
    try {
      const base = normalizeServerUrl(serverUrl);
      if (!base) return resolve({ ok: false, text: 'code-index requires an HTTP(S) server URL' });
      const url = new URL(`${base}/mcp`);
      const conn = resolveAppConnection();
      const central = base === `${conn.serverUrl}/api/central/code-index`;
      if (!central && !token) return resolve({ ok: false, text: 'code-index query token is missing' });
      const payload = JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: tool, arguments: args } });
      let settled = false;
      const done = (ok: boolean, text: string) => { if (!settled) { settled = true; resolve({ ok, text }); } };
      const client = url.protocol === 'https:' ? https : http;
      const req = client.request(url, { method: 'POST', timeout: timeoutMs, headers: {
        'Content-Type': 'application/json', 'Content-Length': String(Buffer.byteLength(payload)),
        ...(central ? authHeaders(conn.authToken) : {}),
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      } }, res => {
        let raw = '';
        res.setEncoding('utf8');
        res.on('data', (chunk: string) => { raw += chunk; });
        res.on('error', err => done(false, `code-index response error: ${err.message}`));
        res.on('end', () => {
          if (res.statusCode !== 200) return done(false, `code-index HTTP ${res.statusCode || 'unknown'}`);
          try {
            const body = JSON.parse(raw);
            const text = body.result?.content?.filter((c: any) => c.type === 'text').map((c: any) => c.text).join('\n');
            if (body.error) return done(false, `code-index RPC error: ${body.error.message || 'unknown'}`);
            if (body.result?.isError) return done(false, String(text || 'code-index tool error').replace(/\s+/g, ' ').slice(0, 300));
            if (typeof text !== 'string') return done(false, 'code-index returned an invalid response');
            done(true, text);
          } catch { done(false, 'code-index returned invalid JSON'); }
        });
      });
      req.on('error', err => done(false, `code-index connection failed: ${err.message}`));
      req.on('timeout', () => { done(false, 'code-index request timed out'); req.destroy(); });
      req.end(payload);
    } catch (err: any) { resolve({ ok: false, text: `code-index request failed: ${err?.message || err}` }); }
  });
}

export function codeIndexWorkerEnv(target: CodeIndexTarget, token: string): Record<string, string> {
  return { SANTA_CODE_INDEX_URL: target.serverUrl, SANTA_CODE_INDEX_PROJECT: target.projectId,
           SANTA_CODE_INDEX_WORKTREE: target.worktreeId, SANTA_CODE_INDEX_TOKEN: token };
}

/**
 * Per-attempt worker note. The command prefix is declared ONCE (the old form repeated it per subcommand,
 * ~1.8k chars); the runner already sets SANTA_CODE_INDEX_* env for this worktree, so the env/flag
 * precedence rules are left to the CLI usage text and are not repeated here.
 */
export function codeIndexWorkerNote(target: CodeIndexTarget, cmd: string): string {
  const template: string = loadTemplate('prompts').codeIndexNote;
  return template.replace(/\{(project|cli)\}/g, (_, key) => key === 'project' ? target.projectId : cmd);
}

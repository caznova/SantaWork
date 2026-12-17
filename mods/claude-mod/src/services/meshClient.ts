/**
 * `santaclaude mesh ...` — SantaWork Mesh (Req 10): status / init / invite / join / peers / set-master / leave.
 * Talks to the local dashboard's `/api/mesh/*`; auth token comes from the mod's saved app connection.
 */
import * as http from 'node:http';
import * as https from 'node:https';
import { hostname } from 'node:os';
import { authHeaders, resolveAppConnection } from './appConfig';

const USAGE = 'usage: mesh status | init [--id <id>] [--name <name>] [--url <url>] | invite [--ttl <s>] [--one]'
  + ' | join --master <url> --token <invite> [--id <id>] [--name <name>] [--url <url>] | peers'
  + ' | set-master <node_id> [--force] | leave';

type Opts = { _: string[]; [k: string]: string | boolean | string[] };

function parseArgs(argv: string[]): Opts {
  const o: Opts = { _: [] };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith('--')) {
      const key = a.slice(2);
      const next = argv[i + 1];
      if (next !== undefined && !next.startsWith('--')) { o[key] = next; i++; } else { o[key] = true; }
    } else o._.push(a);
  }
  return o;
}

function req(base: string, token: string, method: string, path: string, body?: unknown): Promise<{ status: number; data: any }> {
  return new Promise((resolve, reject) => {
    const u = new URL(base.replace(/\/$/, '') + path);
    const mod = u.protocol === 'https:' ? https : http;
    const data = body === undefined ? undefined : JSON.stringify(body);
    const headers: Record<string, string> = { ...authHeaders(token) };
    if (data !== undefined) { headers['Content-Type'] = 'application/json'; headers['Content-Length'] = String(Buffer.byteLength(data)); }
    const r = mod.request(u, { method, headers }, res => {
      let buf = '';
      res.setEncoding('utf8');
      res.on('data', c => { buf += c; });
      res.on('end', () => {
        let d: any = {};
        try { d = buf ? JSON.parse(buf) : {}; } catch { d = { raw: buf }; }
        resolve({ status: res.statusCode || 0, data: d });
      });
    });
    r.on('error', reject);
    r.setTimeout(10000, () => r.destroy(new Error('dashboard request timed out')));
    if (data !== undefined) r.write(data);
    r.end();
  });
}

const str = (v: string | boolean | string[] | undefined): string => (typeof v === 'string' ? v : '');

/** CLI subcommand. Resolves to the process exit code. */
export async function runMeshCli(args: string[], out: (line: string) => void = console.log): Promise<number> {
  const o = parseArgs(args);
  const [cmd, ...rest] = o._;
  if (!cmd || cmd === 'help' || cmd === '--help') { out(USAGE); return cmd ? 0 : 1; }
  const conn = resolveAppConnection();
  if (!conn.enabled || !conn.serverUrl) { out('SantaWork server URL is not configured (run: mod-config --url <http://...>)'); return 2; }
  const call = (method: string, path: string, body?: unknown) => req(conn.serverUrl, conn.authToken, method, path, body);
  const fail = (r: { status: number; data: any }): number => { out(`error: ${r.data?.message || r.data?.error || `HTTP ${r.status}`}`); return 1; };
  try {
    switch (cmd) {
      case 'status': { const r = await call('GET', '/api/mesh/status'); return r.status === 200 ? (out(JSON.stringify(r.data, null, 2)), 0) : fail(r); }
      case 'peers': { const r = await call('GET', '/api/mesh/peers'); return r.status === 200 ? (out(JSON.stringify(r.data.peers, null, 2)), 0) : fail(r); }
      case 'init': {
        const r = await call('POST', '/api/mesh/init', { node_id: str(o.id) || undefined, node_name: str(o.name) || undefined, advertise_url: str(o.url) || undefined });
        return r.status === 200 ? (out(`master: ${r.data.node_id} @ ${r.data.advertise_url} (epoch ${r.data.master_epoch})`), 0) : fail(r);
      }
      case 'invite': {
        const r = await call('POST', '/api/mesh/invite', { ttl_seconds: Number(str(o.ttl) || 3600), single_use: !o.one });
        return r.status === 200 ? (out(JSON.stringify(r.data, null, 2)), 0) : fail(r);
      }
      case 'join': {
        if (!str(o.master) || !str(o.token)) { out(USAGE); return 1; }
        const r = await call('POST', '/api/mesh/join', { master_url: str(o.master), invite_token: str(o.token), node_id: str(o.id) || `node-${process.pid.toString(36)}`, node_name: str(o.name) || hostname(), advertise_url: str(o.url) || undefined });
        return r.status === 200 ? (out(`joined mesh ${r.data.mesh_id} as ${r.data.role}; master ${r.data.master_node_id} @ ${r.data.master_url}`), 0) : fail(r);
      }
      case 'set-master': {
        if (!rest[0]) { out(USAGE); return 1; }
        const r = await call('POST', '/api/mesh/set-master', { target_node_id: rest[0], force: Boolean(o.force) });
        return r.status === 200 ? (out(`master is now ${r.data.master_node_id} (epoch ${r.data.master_epoch})`), 0) : fail(r);
      }
      case 'leave': { const r = await call('POST', '/api/mesh/leave', {}); return r.status === 200 ? (out('left the mesh; this node is standalone'), 0) : fail(r); }
      default: out(`unknown mesh command: ${cmd}\n${USAGE}`); return 1;
    }
  } catch (err) {
    out(`error: ${err instanceof Error ? err.message : String(err)}`);
    return 1;
  }
}

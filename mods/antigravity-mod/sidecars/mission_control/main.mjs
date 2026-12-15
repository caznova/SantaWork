/**
 * SantaClaude Mission Control & Boss/Swarm Status Band Sidecar Backend (`sidecar_sdk`).
 *
 * Replaces `mods/claude-mod/hooks/role-band.tsx` in Antigravity by serving:
 * 1. Real-time Boss/Swarm role status band polled from `http://127.0.0.1:19898/api/hierarchy`
 * 2. Embedded Mission Control Dashboard (`http://127.0.0.1:19898`) + Compact Swarm/Pools inspector
 * 3. One-click Wake Dashboard & Open in External Browser actions
 */

import { execFile, spawn } from 'node:child_process';
import { existsSync, readFileSync, realpathSync } from 'node:fs';
import { request as httpRequest } from 'node:http';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { SidecarApp, Response } from 'sidecar_sdk';
import { formatRoleBand, nextRole, TIMEOUT_MS } from './roleBandState.mjs';

const __dirname = dirname(fileURLToPath(import.meta.url));
const SWARM_ENV_KEYS = [
  'SANTA_SWARM',
  'SANTA_ROLE',
  'SANTA_PIPELINE_ID',
  'SANTA_PARENT_SESSION',
  'SANTA_PROJECT',
  'SANTA_TASK_ID',
];

function resolveSantaRoot() {
  let realDir = __dirname;
  try {
    realDir = realpathSync(__dirname);
  } catch { /* ignore */ }
  const fromSidecar = resolve(realDir, '..', '..', '..', '..');
  const candidates = [
    process.env.SANTAWORK_ROOT || process.env.SANTACLAUDE_ROOT,
    fromSidecar,
    resolve(realDir, '..', '..', '..'), // Legacy checkout
    join(homedir(), 'projects', 'SantaWork'),
  ].filter(Boolean);
  for (const c of candidates) {
    if (existsSync(join(c, 'dashboard', 'server.py'))) return c;
  }
  return candidates[candidates.length - 1];
}

function dashboardPort() {
  return Number(process.env.SANTAWORK_PORT || process.env.SANTA_DASHBOARD_PORT) || 19898;
}

function dashboardBaseUrl() {
  return `http://127.0.0.1:${dashboardPort()}`;
}

function daemonEnv() {
  const env = { ...process.env };
  for (const k of SWARM_ENV_KEYS) delete env[k];
  return env;
}

function fetchDashboardJson(path, timeoutMs = TIMEOUT_MS) {
  return new Promise(resolvePromise => {
    let settled = false;
    const finish = val => {
      if (settled) return;
      settled = true;
      resolvePromise(val);
    };
    const timer = setTimeout(() => {
      try { req.destroy(); } catch { /* ignore */ }
      finish(null);
    }, timeoutMs);

    const req = httpRequest({
      hostname: '127.0.0.1',
      port: dashboardPort(),
      path,
      method: 'GET',
      timeout: timeoutMs,
    }, res => {
      let raw = '';
      res.setEncoding('utf8');
      res.on('data', chunk => { raw += chunk; });
      res.on('end', () => {
        clearTimeout(timer);
        if ((res.statusCode || 0) < 200 || (res.statusCode || 0) >= 300) {
          finish(null);
          return;
        }
        try {
          finish(JSON.parse(raw));
        } catch {
          finish(null);
        }
      });
      res.on('error', () => { clearTimeout(timer); finish(null); });
    });

    req.on('error', () => { clearTimeout(timer); finish(null); });
    req.on('timeout', () => {
      clearTimeout(timer);
      try { req.destroy(); } catch { /* ignore */ }
      finish(null);
    });
    req.end();
  });
}

// Per-conversation Role state cache (mirrors `const role = atom(...)` in `role-band.tsx`)
const roleByConversation = new Map();

const app = new SidecarApp();

app.page('/', () => readFileSync(join(__dirname, 'index.html'), 'utf-8'));

app.api(
  '/styles.css',
  () => new Response(readFileSync(join(__dirname, 'styles.css'), 'utf-8'), { contentType: 'text/css' }),
  'GET'
);

app.api(
  '/app.js',
  () => new Response(readFileSync(join(__dirname, 'app.js'), 'utf-8'), { contentType: 'application/javascript' }),
  'GET'
);

app.api('/api/role-state', async data => {
  const convId = String(data?.conversationId || app.config.conversationId || '').trim();
  const key = convId || '__default__';
  const [hierarchy, status] = await Promise.all([
    fetchDashboardJson('/api/hierarchy', TIMEOUT_MS),
    fetchDashboardJson('/api/status', TIMEOUT_MS),
  ]);

  const now = Date.now();
  const prev = roleByConversation.get(key) || null;

  let result;
  if (hierarchy && typeof hierarchy === 'object') {
    const projects = Array.isArray(hierarchy.projects) ? hierarchy.projects : [];
    const allBosses = projects.flatMap(p => Array.isArray(p?.bosses) ? p.bosses : []);
    let boss = convId ? allBosses.find(b => b?.session_id === convId) : null;
    if (!boss && !convId && allBosses.length > 0) {
      boss = allBosses[allBosses.length - 1];
    }
    result = { ok: true, boss: boss || null };
  } else {
    result = { ok: false };
  }

  const role = nextRole(prev, result, now);
  roleByConversation.set(key, role);

  const band = formatRoleBand(role, now);
  const projects = Array.isArray(hierarchy?.projects) ? hierarchy.projects : [];

  return {
    conversationId: convId || null,
    dashboardUrl: dashboardBaseUrl(),
    role,
    band,
    summary: {
      workers: Array.isArray(status?.workers) ? status.workers : [],
      pools: Array.isArray(status?.pools) ? status.pools : [],
      git: status?.git || null,
      observability: status?.observability || null,
      projects: projects.map(p => ({
        name: p?.name || 'unknown',
        bosses: (Array.isArray(p?.bosses) ? p.bosses : []).map(b => ({
          session_id: b.session_id,
          label: b.label || String(b.session_id || '').slice(0, 8),
          status: b.status || 'active',
          children_count: Array.isArray(b.children) ? b.children.length : 0,
        })),
      })),
    },
  };
}, 'GET');

app.api('/api/wake-dashboard', async () => {
  const existing = await fetchDashboardJson('/api/status', 600);
  if (existing) {
    return { ok: true, alreadyRunning: true, dashboardUrl: dashboardBaseUrl() };
  }
  const santaRoot = resolveSantaRoot();
  const dashScript = join(santaRoot, 'dashboard', 'server.py');
  if (!existsSync(dashScript)) {
    return { ok: false, error: `dashboard/server.py not found at ${dashScript}` };
  }
  try {
    const child = spawn('python3', [dashScript], {
      detached: true,
      stdio: 'ignore',
      env: daemonEnv(),
    });
    child.unref();
  } catch (err) {
    return { ok: false, error: err?.message || String(err) };
  }

  for (let i = 0; i < 6; i++) {
    await new Promise(r => setTimeout(r, 250));
    const check = await fetchDashboardJson('/api/status', 500);
    if (check) {
      return { ok: true, started: true, dashboardUrl: dashboardBaseUrl() };
    }
  }
  return { ok: true, starting: true, dashboardUrl: dashboardBaseUrl() };
}, 'POST');

app.api('/api/open-browser', async () => {
  const url = dashboardBaseUrl();
  return new Promise(resolvePromise => {
    execFile('open', [url], { timeout: 4000 }, err => {
      if (err) {
        resolvePromise({ ok: false, dashboardUrl: url, error: err.message });
      } else {
        resolvePromise({ ok: true, dashboardUrl: url });
      }
    });
  });
}, 'POST');

app.run();

import * as fs from 'fs';
import * as http from 'http';
import * as https from 'https';
import * as path from 'path';
import { cliSessionId } from './agentMail';
import { authHeaders, resolveAppConnection } from './appConfig';

const KNOWN_HOST_URLS: Record<string, string> = {
  mac: 'http://127.0.0.1:19898',
  local: 'http://127.0.0.1:19898',
};
const TIMEOUT_MS = 10_000;

export interface GoalApiResponse {
  status: number;
  body: any;
  raw: string;
}

export class GoalClientError extends Error {
  constructor(message: string, readonly status?: number, readonly body?: any) {
    super(message);
    this.name = 'GoalClientError';
  }
}

const GOAL_USAGE = [
  'usage: goal <subcommand> [options]',
  '',
  'Global option: [--host <url|mac|local>] (overrides SANTA_DASHBOARD_URL / SANTA_GOALS_URL)',
  '',
  'Subcommands:',
  '  create --title <text> [--description <text>] [--project <name>] [--cwd <dir>] [--mail-thread <tid>]',
  '         [--session <sid> | --unowned] [--id <id>] [--grace <sec>] [--max-nudges <n>]',
  '         [--no-auto-continue] [--require-review] [--strict] (--milestones <json> | --file <spec.json>) [--json]',
  '  list [--status open|active|paused|blocked|done|cancelled|all] [--project <name>] [--cwd <dir>] [--session <sid>] [--json]',
  '  status [<goalId>] [--session <sid>] [--cwd <dir>] [--json]',
  '  update <goalId> [--title <text>] [--description <text>] [--project <name>] [--cwd <dir>] [--mail-thread <tid>] [--require-review | --no-require-review] [--json]',
  '  milestone <goalId> <milestoneId> [--status pending|in_progress|verified|done|blocked|skipped]',
  '            [--evidence <text>] [--reason <text>] [--pipeline <pid>] [--title <text>] [--acceptance <text>]',
  '            [--depends M1,M2] [--kind work|verify|review|deploy] [--seq <n>] [--scope a,b] [--verify-cmd <cmd>] [--weight <n>] [--target-host <h>] [--force] [--strict] [--json]',
  '  add-milestone <goalId> --title <text> [--id <M#>] [--kind work|verify|review|deploy]',
  '                [--depends M1,M2] [--acceptance <text>] [--scope a,b] [--verify-cmd <cmd>] [--weight <n>] [--target-host <h>] [--json]',
  '  delete-milestone <goalId> <milestoneId> [--force] [--json]',
  '  link-pipeline <goalId> <pipelineId> [--milestone <M#>] [--json]',
  '  complete <goalId> [--json]',
  '  reopen <goalId> [--reason <text>] [--json]',
  '  block <goalId> --reason <text> [--json]',
  '  pause <goalId> [--json]',
  '  resume <goalId> [--json]',
  '  cancel <goalId> [--reason <text>] [--json]',
  '  delete <goalId> [--json]',
  '  reassign <goalId> (--session <sid> | --unowned) [--json]',
  '  auto-continue <goalId> [--on | --off] [--grace <sec>] [--max-nudges <n>] [--json]',
  '  nudge <goalId> [--json]',
].join('\n');

function dashboardBaseUrl(env: NodeJS.ProcessEnv = process.env, hostOverride?: string): URL {
  const hostRaw = hostOverride ? (KNOWN_HOST_URLS[hostOverride.toLowerCase()] || hostOverride) : undefined;
  const raw = hostRaw || env.SANTA_GOALS_URL || env.SANTA_DASHBOARD_URL || resolveAppConnection(env).serverUrl;
  let url: URL;
  try { url = new URL(raw); }
  catch { throw new GoalClientError(`goal: invalid SANTA_DASHBOARD_URL: ${raw}`); }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new GoalClientError(`goal: unsupported dashboard protocol: ${url.protocol}`);
  }
  return url;
}

function endpoint(pathname: string, query?: Record<string, string | undefined>, env: NodeJS.ProcessEnv = process.env, hostOverride?: string): URL {
  const base = dashboardBaseUrl(env, hostOverride);
  const prefix = base.pathname.replace(/\/$/, '');
  const url = new URL(`${prefix}/api/svc/goals/${pathname.replace(/^\//, '')}`, base);
  for (const [k, v] of Object.entries(query || {})) {
    if (v !== undefined && v !== '') url.searchParams.set(k, v);
  }
  return url;
}

export function requestGoalApi(
  method: 'GET' | 'POST',
  pathname: string,
  opts: { query?: Record<string, string | undefined>; body?: unknown; env?: NodeJS.ProcessEnv; host?: string; timeoutMs?: number } = {},
): Promise<GoalApiResponse> {
  const url = endpoint(pathname, opts.query, opts.env, opts.host);
  const mod = url.protocol === 'https:' ? https : http;
  const payload = method === 'POST' ? JSON.stringify(opts.body ?? {}) : undefined;
  const timeoutMs = opts.timeoutMs ?? TIMEOUT_MS;
  const headers: Record<string, string> = { Accept: 'application/json', ...authHeaders(resolveAppConnection(opts.env ?? process.env).authToken) };
  if (payload !== undefined) {
    headers['Content-Type'] = 'application/json';
    headers['Content-Length'] = String(Buffer.byteLength(payload));
    headers['Origin'] = url.origin;
  }
  return new Promise((resolve, reject) => {
    const req = mod.request(url, { method, headers, timeout: timeoutMs }, res => {
      let raw = '';
      res.setEncoding('utf8');
      res.on('data', chunk => { raw += chunk; });
      res.on('end', () => {
        let body: any = null;
        try { body = raw ? JSON.parse(raw) : null; } catch { body = null; }
        resolve({ status: res.statusCode ?? 0, body, raw });
      });
    });
    req.on('timeout', () => { req.destroy(new GoalClientError(`goal: dashboard timed out after ${timeoutMs}ms`)); });
    req.on('error', (err: NodeJS.ErrnoException) => {
      if (err instanceof GoalClientError) return reject(err);
      const hint = err.code === 'ECONNREFUSED' ? ` (is SantaClaude Dashboard running at ${url.origin}?)` : '';
      reject(new GoalClientError(`goal: dashboard request failed: ${err.message}${hint}`));
    });
    if (payload !== undefined) req.write(payload);
    req.end();
  });
}

function parseFlags(argv: string[]): { positionals: string[]; flags: Record<string, string | boolean> } {
  const positionals: string[] = [];
  const flags: Record<string, string | boolean> = {};
  const boolFlags = new Set([
    'json', 'help', 'h', 'unowned', 'no-auto-continue', 'require-review', 'no-require-review',
    'force', 'strict', 'on', 'off',
  ]);
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === '--') {
      positionals.push(...argv.slice(i + 1));
      break;
    }
    if (arg === '-h') {
      flags.help = true;
      continue;
    }
    if (arg.startsWith('--')) {
      const eq = arg.indexOf('=');
      if (eq !== -1) {
        flags[arg.slice(2, eq)] = arg.slice(eq + 1);
      } else {
        const key = arg.slice(2);
        if (boolFlags.has(key)) {
          flags[key] = true;
        } else {
          if (i + 1 >= argv.length) throw new GoalClientError(`goal: missing value for --${key}`);
          flags[key] = argv[++i];
        }
      }
    } else {
      positionals.push(arg);
    }
  }
  return { positionals, flags };
}

function strFlag(flags: Record<string, string | boolean>, key: string): string | undefined {
  const v = flags[key];
  return typeof v === 'string' ? v : undefined;
}

function numFlag(flags: Record<string, string | boolean>, key: string): number | undefined {
  const raw = strFlag(flags, key);
  if (raw === undefined) return undefined;
  const n = Number(raw);
  if (!Number.isInteger(n)) throw new GoalClientError(`goal: --${key} must be an integer, got ${raw}`);
  return n;
}

function progressBar(percent: number, width = 10): string {
  const clamped = Math.max(0, Math.min(100, percent));
  const filled = Math.round((clamped / 100) * width);
  return `[${'█'.repeat(filled)}${'░'.repeat(width - filled)}]`;
}

function milestoneGlyph(m: any, unblockedSet: Set<string>): string {
  switch (m.status) {
    case 'done':
    case 'verified':
      return '✓';
    case 'in_progress':
      return '▶';
    case 'blocked':
      return '⛔';
    case 'skipped':
      return '–';
    default:
      return unblockedSet.has(m.id) ? '○' : '⏳';
  }
}

export function formatGoal(goal: any, events?: any[]): string {
  const prog = goal.progress || { percent: 0, completed: 0, total: 0, unblocked_ids: [] };
  const unblocked = new Set<string>(prog.unblocked_ids || []);
  const auto = goal.auto_continue
    ? `auto: on (nudges ${goal.nudges_sent}/${goal.max_nudges}, grace ${goal.grace_seconds}s)`
    : 'auto: off';
  const lines = [
    `🎯 ${goal.title} [${goal.id}] — ${String(goal.status || '').toUpperCase()}`,
    `   ${progressBar(prog.percent)} ${prog.percent}% (${prog.completed}/${prog.total}) · project: ${goal.project} · ${auto}`,
  ];
  if (goal.description) lines.push(`   description: ${String(goal.description).slice(0, 600)}`);
  if (goal.owner_chat_sid) lines.push(`   owner chat: ${goal.owner_chat_sid}`);
  if (goal.mail_thread) lines.push(`   mail thread: ${goal.mail_thread}`);
  if (goal.require_review) lines.push(`   review gate: required (${prog.review_satisfied ? 'satisfied' : 'pending'})`);
  if (goal.blocked_reason) lines.push(`   ⛔ blocked: ${goal.blocked_reason}`);
  if (Array.isArray(prog.quality_warnings) && prog.quality_warnings.length) {
    for (const w of prog.quality_warnings) lines.push(`   ⚠️ ${w}`);
  }
  if (Array.isArray(goal.milestones) && goal.milestones.length) {
    lines.push('   Milestones:');
    for (const m of goal.milestones) {
      const g = milestoneGlyph(m, unblocked);
      const deps = Array.isArray(m.depends_on) && m.depends_on.length ? ` (after: ${m.depends_on.join(',')})` : '';
      const kind = m.kind && m.kind !== 'work' ? ` [${m.kind}]` : '';
      const wt = m.weight && Number(m.weight) > 1 ? ` w=${m.weight}` : '';
      const host = m.target_host ? ` @${m.target_host}` : '';
      const ev = m.evidence ? ` — ${String(m.evidence).slice(0, 300)}` : '';
      const br = m.blocked_reason ? ` — blocked: ${m.blocked_reason}` : '';
      const pipes = Array.isArray(m.pipeline_ids) && m.pipeline_ids.length ? ` {${m.pipeline_ids.join(',')}}` : '';
      lines.push(`     ${g} ${m.id}${kind}${wt}${host}: ${m.title} (${m.status})${deps}${pipes}${ev}${br}`);
      if (m.acceptance) lines.push(`        accept: ${String(m.acceptance).slice(0, 300)}`);
      if (Array.isArray(m.scope) && m.scope.length) lines.push(`        scope: ${m.scope.join(', ')}`);
      if (m.verify_cmd) lines.push(`        verify: ${String(m.verify_cmd).slice(0, 200)}`);
    }
  }
  if (Array.isArray(events) && events.length) {
    lines.push('   Recent events:');
    for (const e of events.slice(-5)) {
      lines.push(`     · ${e.kind} (${e.actor}): ${e.detail}`);
    }
  }
  return lines.join('\n');
}

export function formatGoalList(goals: any[]): string {
  if (!goals.length) return '🎯 No matching project goals.';
  return goals.map(g => {
    const p = g.progress || { percent: 0, completed: 0, total: 0, unblocked_ids: [] };
    const next = p.unblocked_ids?.length ? ` · next: ${p.unblocked_ids.join(',')}` : '';
    const owner = g.owner_chat_sid ? ` · owner: ${String(g.owner_chat_sid).slice(0, 12)}` : '';
    return `${g.id}  ${String(g.status || '').padEnd(9)}  ${progressBar(p.percent)} ${String(p.percent).padStart(3)}% (${p.completed}/${p.total})  ${g.project} — ${g.title}${next}${owner}`;
  }).join('\n');
}

function apiError(res: GoalApiResponse, fallback: string): string {
  const msg = res.body?.message || res.body?.error || res.raw?.slice(0, 240) || fallback;
  return `❌ goal failed (HTTP ${res.status || 'n/a'}): ${msg}`;
}

export async function fetchActiveGoalBlock(
  cwd: string,
  sid?: string,
  env: NodeJS.ProcessEnv = process.env,
  timeoutMs = 1200,
): Promise<string> {
  try {
    const res = await requestGoalApi('GET', 'for-session', {
      query: { session_id: sid || cliSessionId(env), cwd },
      env,
      timeoutMs,
    });
    const goal = res.status === 200 ? res.body?.goal : null;
    if (!goal || !goal.id || !['active', 'blocked', 'paused'].includes(goal.status)) return '';
    const prog = goal.progress || { percent: 0, completed: 0, total: 0, unblocked: [], in_progress: [], blocked: [] };
    const lines = [
      `--- [SantaClaude Active Goal: ${goal.title} (${goal.id}) — ${goal.status.toUpperCase()} ${prog.percent}% (${prog.completed}/${prog.total})] ---`,
    ];
    if (goal.description) lines.push(`Description: ${String(goal.description).slice(0, 260)}`);
    if (goal.blocked_reason) lines.push(`Blocked: ${goal.blocked_reason}`);
    const byId = new Map<string, any>((goal.milestones || []).map((m: any) => [m.id, m]));
    if (Array.isArray(prog.in_progress) && prog.in_progress.length) {
      lines.push('In progress: ' + prog.in_progress.slice(0, 5).map((id: string) => {
        const m = byId.get(id);
        return m ? `${id} (${String(m.title).slice(0, 70)})` : id;
      }).join('; '));
    }
    if (Array.isArray(prog.unblocked) && prog.unblocked.length) {
      lines.push('Next unblocked: ' + prog.unblocked.slice(0, 5).map((u: any) =>
        `${u.id} (${String(u.title).slice(0, 70)})${u.acceptance ? ` [accept: ${String(u.acceptance).slice(0, 120)}]` : ''}`,
      ).join('; '));
    } else if (prog.can_complete) {
      lines.push(`All milestones complete! Run \`goal complete ${goal.id}\` to close at 100%.`);
    }
    lines.push(`Keep updated: \`goal milestone ${goal.id} <M#> --status done --evidence "..."\` (or pass \`--goal ${goal.id} --milestone <M#>\` to \`run\`).`);
    lines.push('---');
    return lines.join('\n');
  } catch {
    return '';
  }
}

export async function runGoalCli(
  argv: string[],
  io: { stdout?: (s: string) => void; stderr?: (s: string) => void; env?: NodeJS.ProcessEnv; cwd?: string } = {},
): Promise<number> {
  const out = io.stdout ?? (s => console.log(s));
  const err = io.stderr ?? (s => console.error(s));
  const env = io.env ?? process.env;
  const cwd = io.cwd ?? process.cwd();

  const sub = argv[0];
  if (!sub || sub === 'help' || sub === '--help' || sub === '-h') {
    out(GOAL_USAGE);
    return 0;
  }

  let parsed: { positionals: string[]; flags: Record<string, string | boolean> };
  try {
    parsed = parseFlags(argv.slice(1));
  } catch (e) {
    err(e instanceof Error ? e.message : String(e));
    return 2;
  }
  const { positionals, flags } = parsed;
  if (flags.help) {
    out(GOAL_USAGE);
    return 0;
  }
  const asJson = flags.json === true;
  const host = strFlag(flags, 'host');

  try {
    if (sub === 'create') {
      let spec: Record<string, any> = {};
      const fileArg = strFlag(flags, 'file');
      if (fileArg) {
        const resolved = path.resolve(cwd, fileArg);
        try {
          spec = JSON.parse(fs.readFileSync(resolved, 'utf8'));
        } catch (e) {
          throw new GoalClientError(`goal create: cannot read --file ${fileArg}: ${e instanceof Error ? e.message : e}`);
        }
        if (!spec || typeof spec !== 'object' || Array.isArray(spec)) {
          throw new GoalClientError('goal create: --file must contain a JSON object');
        }
      }
      const title = strFlag(flags, 'title') ?? spec.title;
      if (!title) throw new GoalClientError('goal create: --title (or title in --file) is required');
      let milestones = spec.milestones;
      const msRaw = strFlag(flags, 'milestones');
      if (msRaw !== undefined) {
        try { milestones = JSON.parse(msRaw); }
        catch (e) { throw new GoalClientError(`goal create: invalid --milestones JSON: ${e instanceof Error ? e.message : e}`); }
      }
      if (!Array.isArray(milestones) || !milestones.length) {
        throw new GoalClientError('goal create: --milestones (JSON array) or milestones in --file is required');
      }
      const unowned = flags.unowned === true;
      const ownerSid = unowned ? null : (strFlag(flags, 'session') ?? spec.owner_chat_sid ?? cliSessionId(env) ?? null);
      const body: Record<string, any> = {
        ...spec,
        title,
        cwd: path.resolve(cwd, strFlag(flags, 'cwd') ?? spec.cwd ?? cwd),
        milestones,
        owner_chat_sid: ownerSid,
      };
      if (strFlag(flags, 'id')) body.id = strFlag(flags, 'id');
      if (strFlag(flags, 'description') !== undefined) body.description = strFlag(flags, 'description');
      if (strFlag(flags, 'project')) body.project = strFlag(flags, 'project');
      if (strFlag(flags, 'mail-thread')) body.mail_thread = strFlag(flags, 'mail-thread');
      if (numFlag(flags, 'grace') !== undefined) body.grace_seconds = numFlag(flags, 'grace');
      if (numFlag(flags, 'max-nudges') !== undefined) body.max_nudges = numFlag(flags, 'max-nudges');
      if (flags['no-auto-continue']) body.auto_continue = false;
      if (flags['require-review']) body.require_review = true;
      if (flags.strict) body.strict = true;

      const res = await requestGoalApi('POST', 'create', { body, env, host });
      if (res.status < 200 || res.status >= 300) { err(apiError(res, 'create failed')); return 1; }
      out(asJson ? JSON.stringify(res.body, null, 2) : formatGoal(res.body.goal));
      return 0;
    }

    if (sub === 'update') {
      const [goalId] = positionals;
      if (!goalId) { err('usage: goal update <goalId> [--title ...] [--description ...] [--project ...] [--cwd ...] [--mail-thread ...] [--require-review|--no-require-review]'); return 2; }
      const body: Record<string, any> = { goal_id: goalId };
      if (strFlag(flags, 'title') !== undefined) body.title = strFlag(flags, 'title');
      if (strFlag(flags, 'description') !== undefined) body.description = strFlag(flags, 'description');
      if (strFlag(flags, 'project') !== undefined) body.project = strFlag(flags, 'project');
      if (strFlag(flags, 'cwd') !== undefined) body.cwd = path.resolve(cwd, strFlag(flags, 'cwd')!);
      if (strFlag(flags, 'mail-thread') !== undefined) body.mail_thread = strFlag(flags, 'mail-thread');
      if (flags['require-review']) body.require_review = true;
      if (flags['no-require-review']) body.require_review = false;
      const res = await requestGoalApi('POST', 'update', { body, env, host });
      if (res.status !== 200) { err(apiError(res, 'update failed')); return 1; }
      out(asJson ? JSON.stringify(res.body, null, 2) : formatGoal(res.body.goal));
      return 0;
    }

    if (sub === 'list') {
      const res = await requestGoalApi('GET', 'list', {
        query: {
          status: strFlag(flags, 'status') ?? 'open',
          project: strFlag(flags, 'project'),
          cwd: strFlag(flags, 'cwd') ? path.resolve(cwd, strFlag(flags, 'cwd')!) : undefined,
          owner_chat_sid: strFlag(flags, 'session'),
        },
        env,
        host,
      });
      if (res.status !== 200) { err(apiError(res, 'list failed')); return 1; }
      out(asJson ? JSON.stringify(res.body, null, 2) : formatGoalList(res.body.goals || []));
      return 0;
    }

    if (sub === 'status') {
      const goalId = positionals[0];
      if (goalId) {
        const res = await requestGoalApi('GET', 'get', { query: { id: goalId }, env, host });
        if (res.status !== 200) { err(apiError(res, 'status failed')); return 1; }
        out(asJson ? JSON.stringify(res.body, null, 2) : formatGoal(res.body.goal, res.body.events));
        return 0;
      }
      const sid = strFlag(flags, 'session') ?? cliSessionId(env);
      const targetCwd = path.resolve(cwd, strFlag(flags, 'cwd') ?? cwd);
      const res = await requestGoalApi('GET', 'for-session', { query: { session_id: sid, cwd: targetCwd }, env, host });
      if (res.status !== 200) { err(apiError(res, 'status failed')); return 1; }
      if (!res.body?.goal) {
        out(asJson ? JSON.stringify(res.body, null, 2) : '🎯 No active project goal for this session/project.');
        return 0;
      }
      out(asJson ? JSON.stringify(res.body, null, 2) : formatGoal(res.body.goal));
      return 0;
    }

    if (sub === 'milestone') {
      const [goalId, milestoneId] = positionals;
      if (!goalId || !milestoneId) {
        err('usage: goal milestone <goalId> <milestoneId> [--status ...] [--evidence ...] [--reason ...] [--pipeline ...] [--depends M1,M2] [--scope a,b] [--verify-cmd ...] [--weight N]');
        return 2;
      }
      const body: Record<string, any> = { goal_id: goalId, milestone_id: milestoneId };
      for (const [flag, key] of [
        ['status', 'status'], ['evidence', 'evidence'], ['reason', 'blocked_reason'],
        ['pipeline', 'pipeline_id'], ['title', 'title'], ['acceptance', 'acceptance'],
        ['kind', 'kind'], ['verify-cmd', 'verify_cmd'], ['target-host', 'target_host'],
      ] as const) {
        const v = strFlag(flags, flag);
        if (v !== undefined) body[key] = v;
      }
      const depsRaw = strFlag(flags, 'depends');
      if (depsRaw !== undefined) body.depends_on = depsRaw.split(',').map(s => s.trim()).filter(Boolean);
      const scopeRaw = strFlag(flags, 'scope');
      if (scopeRaw !== undefined) body.scope = scopeRaw.split(',').map(s => s.trim()).filter(Boolean);
      if (numFlag(flags, 'seq') !== undefined) body.seq = numFlag(flags, 'seq');
      if (numFlag(flags, 'weight') !== undefined) body.weight = numFlag(flags, 'weight');
      if (flags.force) body.force = true;
      if (flags.strict) body.strict = true;
      const res = await requestGoalApi('POST', 'milestone', { body, env, host });
      if (res.status !== 200) { err(apiError(res, 'milestone update failed')); return 1; }
      if (asJson) {
        out(JSON.stringify(res.body, null, 2));
      } else {
        out(formatGoal(res.body.goal));
        if (res.body.ready_to_complete) {
          out(`\n✅ All milestones satisfied! Run \`goal complete ${goalId}\` to close at 100%.`);
        }
      }
      return 0;
    }

    if (sub === 'add-milestone') {
      const [goalId] = positionals;
      const title = strFlag(flags, 'title');
      if (!goalId || !title) {
        err('usage: goal add-milestone <goalId> --title <text> [--id <M#>] [--kind work|verify|review|deploy] [--depends M1,M2] [--acceptance <text>] [--scope a,b] [--verify-cmd <cmd>] [--weight <n>]');
        return 2;
      }
      const depsRaw = strFlag(flags, 'depends');
      const scopeRaw = strFlag(flags, 'scope');
      const body: Record<string, any> = {
        goal_id: goalId,
        title,
        depends_on: depsRaw ? depsRaw.split(',').map(s => s.trim()).filter(Boolean) : [],
      };
      if (strFlag(flags, 'id')) body.id = strFlag(flags, 'id');
      if (strFlag(flags, 'kind')) body.kind = strFlag(flags, 'kind');
      if (strFlag(flags, 'acceptance') !== undefined) body.acceptance = strFlag(flags, 'acceptance');
      if (scopeRaw !== undefined) body.scope = scopeRaw.split(',').map(s => s.trim()).filter(Boolean);
      if (strFlag(flags, 'verify-cmd') !== undefined) body.verify_cmd = strFlag(flags, 'verify-cmd');
      if (numFlag(flags, 'weight') !== undefined) body.weight = numFlag(flags, 'weight');
      if (strFlag(flags, 'target-host') !== undefined) body.target_host = strFlag(flags, 'target-host');
      const res = await requestGoalApi('POST', 'add-milestone', { body, env, host });
      if (res.status !== 200) { err(apiError(res, 'add-milestone failed')); return 1; }
      out(asJson ? JSON.stringify(res.body, null, 2) : formatGoal(res.body.goal));
      return 0;
    }

    if (sub === 'delete-milestone') {
      const [goalId, milestoneId] = positionals;
      if (!goalId || !milestoneId) {
        err('usage: goal delete-milestone <goalId> <milestoneId> [--force]');
        return 2;
      }
      const res = await requestGoalApi('POST', 'delete-milestone', {
        body: { goal_id: goalId, milestone_id: milestoneId, ...(flags.force ? { force: true } : {}) },
        env, host,
      });
      if (res.status !== 200) { err(apiError(res, 'delete-milestone failed')); return 1; }
      out(asJson ? JSON.stringify(res.body, null, 2) : formatGoal(res.body.goal));
      return 0;
    }

    if (sub === 'link-pipeline') {
      const [goalId, pipelineId] = positionals;
      if (!goalId || !pipelineId) {
        err('usage: goal link-pipeline <goalId> <pipelineId> [--milestone <M#>]');
        return 2;
      }
      const body: Record<string, any> = { goal_id: goalId, pipeline_id: pipelineId };
      if (strFlag(flags, 'milestone')) body.milestone_id = strFlag(flags, 'milestone');
      const res = await requestGoalApi('POST', 'link-pipeline', { body, env, host });
      if (res.status !== 200) { err(apiError(res, 'link-pipeline failed')); return 1; }
      out(asJson ? JSON.stringify(res.body, null, 2) : formatGoal(res.body.goal));
      return 0;
    }

    if (sub === 'reassign') {
      const [goalId] = positionals;
      const unowned = flags.unowned === true;
      const sid = unowned ? null : strFlag(flags, 'session');
      if (!goalId || (!unowned && !sid)) {
        err('usage: goal reassign <goalId> (--session <sid> | --unowned)');
        return 2;
      }
      const res = await requestGoalApi('POST', 'status', {
        body: { goal_id: goalId, action: 'reassign', owner_chat_sid: sid },
        env, host,
      });
      if (res.status !== 200) { err(apiError(res, 'reassign failed')); return 1; }
      out(asJson ? JSON.stringify(res.body, null, 2) : formatGoal(res.body.goal));
      return 0;
    }

    if (sub === 'auto-continue') {
      const [goalId, toggle] = positionals;
      if (!goalId) { err('usage: goal auto-continue <goalId> [--on | --off | on | off] [--grace <sec>] [--max-nudges <n>]'); return 2; }
      const body: Record<string, any> = { goal_id: goalId, action: 'auto_continue' };
      if (flags.on || toggle === 'on') body.auto_continue = true;
      if (flags.off || toggle === 'off') body.auto_continue = false;
      if (numFlag(flags, 'grace') !== undefined) body.grace_seconds = numFlag(flags, 'grace');
      if (numFlag(flags, 'max-nudges') !== undefined) body.max_nudges = numFlag(flags, 'max-nudges');
      const res = await requestGoalApi('POST', 'status', { body, env, host });
      if (res.status !== 200) { err(apiError(res, 'auto-continue failed')); return 1; }
      out(asJson ? JSON.stringify(res.body, null, 2) : formatGoal(res.body.goal));
      return 0;
    }

    if (sub === 'delete') {
      const [goalId] = positionals;
      if (!goalId) { err('usage: goal delete <goalId>'); return 2; }
      const res = await requestGoalApi('POST', 'delete', { body: { goal_id: goalId }, env, host });
      if (res.status !== 200) { err(apiError(res, 'delete failed')); return 1; }
      out(asJson ? JSON.stringify(res.body, null, 2) : `🗑️ Deleted paused goal ${goalId}`);
      return 0;
    }

    if (['complete', 'reopen', 'block', 'pause', 'resume', 'cancel'].includes(sub)) {
      const [goalId] = positionals;
      if (!goalId) {
        err(`usage: goal ${sub} <goalId>${sub === 'block' ? ' --reason <text>' : ''}`);
        return 2;
      }
      const reason = strFlag(flags, 'reason');
      if (sub === 'block' && !reason) {
        err('goal block: --reason <text> is required');
        return 2;
      }
      const res = await requestGoalApi('POST', 'status', {
        body: { goal_id: goalId, action: sub, ...(reason ? { reason } : {}) },
        env, host,
      });
      if (res.status !== 200) { err(apiError(res, `${sub} failed`)); return 1; }
      out(asJson ? JSON.stringify(res.body, null, 2) : formatGoal(res.body.goal));
      return 0;
    }

    if (sub === 'nudge') {
      const [goalId] = positionals;
      if (!goalId) { err('usage: goal nudge <goalId>'); return 2; }
      const res = await requestGoalApi('POST', 'nudge', { body: { goal_id: goalId }, env, host });
      if (res.status !== 200) { err(apiError(res, 'nudge failed')); return 1; }
      out(asJson ? JSON.stringify(res.body, null, 2) : `🔔 Woke Boss session ${res.body.session_id} for goal ${goalId}`);
      return 0;
    }

    err(`goal: unknown subcommand ${JSON.stringify(sub)}\n\n${GOAL_USAGE}`);
    return 2;
  } catch (e) {
    err(e instanceof Error ? e.message : String(e));
    return 1;
  }
}

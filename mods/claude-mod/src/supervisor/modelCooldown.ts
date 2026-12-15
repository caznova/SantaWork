import { bootstrapConfig, hasSantaConfig, santaConfigPath, santaworkHome } from './configBootstrap';
import * as fs from 'fs';
import * as path from 'path';
import { ModelBadge } from '../types';
import { stripEffortSuffix } from './cliBackends';

/**
 * Shared provider usage/quota limit cooldowns: ~/.santawork/model-cooldowns.json
 * (same HOME-based state dir as pool-<mode>-<scope>.json; tests set HOME).
 *
 * CONTRACT with the dashboard reader:
 * {"v":1,"models":{"<provider>/<model>":{"until":<epoch seconds float>,"since":<epoch seconds float>,
 *  "reason":"<≤200 chars>","pipeline_id":"<id or null>","task_id":"<id or null>"}}}
 * agy quota cooldowns also write the base model and all named-effort sibling keys.
 */
export interface CooldownEntry {
  until: number;
  since: number;
  reason: string;
  pipeline_id: string | null;
  task_id: string | null;
}

export interface CooldownFile {
  v: 1;
  models: Record<string, CooldownEntry>;
}

const MAX_REASON = 200;
const RESET_GRACE_MS = 60_000;
const MAX_RESET_AHEAD_MS = 6 * 3600_000;
const DEFAULT_COOLDOWN_MINUTES = 30;

let warned = false;
const defaultWarn = (message: string) => console.warn(`🎅 SantaClaude: ${message}`);

function defaultConfigPath(): string {
  const root = process.env.SANTAWORK_ROOT || process.env.SANTACLAUDE_ROOT
    || [path.resolve(__dirname, '..', '..', '..', '..'), path.resolve(__dirname, '..', '..', '..'), path.join(process.env.HOME || '', 'projects', 'SantaWork')]
      .find(hasSantaConfig)
    || path.resolve(__dirname, '..', '..', '..', '..');
  return santaConfigPath(root);
}

function readDefaultCooldownMinutes(configPath: string = defaultConfigPath()): number {
  try {
    bootstrapConfig(configPath);
    const v = Number(JSON.parse(fs.readFileSync(configPath, 'utf8'))?.engine_policy?.usage_limit_cooldown_minutes);
    return Number.isFinite(v) && v > 0 ? v : DEFAULT_COOLDOWN_MINUTES;
  } catch {
    return DEFAULT_COOLDOWN_MINUTES;
  }
}

function trimReason(raw: string): string {
  const clean = raw.replace(/^\[ERR\]\s+|^❌\s+/, '').trim();
  return clean.length > MAX_REASON ? `${clean.slice(0, MAX_REASON - 1)}…` : clean;
}

const USAGE_LIMIT_PATTERNS: RegExp[] = [
  /Usage limit reached for (\d+) hour/i,
  /rate_limit_error[\s\S]*?"code"\s*:\s*"1308"|"code"\s*:\s*"1308"[\s\S]*?rate_limit_error/i,
  /\binsufficient_quota\b/i,
  /exceeded your (?:current )?quota/i,
  /credit balance is too low/i,
  /Individual quota reached/i,
];

const RESOURCE_EXHAUSTED_RESET_RE = /RESOURCE_EXHAUSTED/i;
const RESET_AT_RE = /Your limit will reset at (\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})/i;
const RESET_IN_RE = /Resets in\s+((?:\d+\s*h)?(?:\d+\s*m)?(?:\d+\s*s)?)(?=$|[^a-z0-9])/i;
const NAMED_EFFORTS = ['minimal', 'low', 'medium', 'high', 'xhigh', 'max'];

function durationMs(raw: string): number | null {
  const match = /^(?:(\d+)\s*h)?(?:(\d+)\s*m)?(?:(\d+)\s*s)?$/i.exec(raw.trim());
  if (!match || !match[0]) return null;
  const hours = Number(match[1] || 0);
  const minutes = Number(match[2] || 0);
  const seconds = Number(match[3] || 0);
  return (hours * 3600 + minutes * 60 + seconds) * 1000;
}

function isUsageLimitLine(line: string): boolean {
  const relative = RESET_IN_RE.exec(line);
  return USAGE_LIMIT_PATTERNS.some(rx => rx.test(line))
    || (RESOURCE_EXHAUSTED_RESET_RE.test(line) && relative !== null && durationMs(relative[1]) !== null);
}

function agyCooldownKeys(badge: Pick<ModelBadge, 'provider' | 'model'>): string[] {
  const model = stripEffortSuffix(badge.provider, badge.model);
  const baseKey = cooldownKey({ ...badge, model });
  return [baseKey, ...NAMED_EFFORTS.map(effort => `${baseKey}-${effort}`)];
}

/**
 * Scans log lines for a provider usage/quota limit (multi-hour quota or depleted balance, NOT transient 429s).
 * Returns `{ until (ms epoch), reason (≤200 chars) }` or `null`.
 */
export function detectUsageLimit(lines: string[], now = Date.now(), configPath?: string): { until: number; reason: string } | null {
  for (let i = lines.length - 1; i >= 0; i--) {
    const line = lines[i] || '';
    if (!isUsageLimitLine(line)) continue;
    let until = 0;
    const m = RESET_AT_RE.exec(line);
    if (m) {
      const parsed = new Date(
        Number(m[1]), Number(m[2]) - 1, Number(m[3]),
        Number(m[4]), Number(m[5]), Number(m[6]),
      ).getTime();
      if (Number.isFinite(parsed) && parsed > now && parsed - now <= MAX_RESET_AHEAD_MS) {
        until = parsed + RESET_GRACE_MS;
      }
    } else {
      const relative = RESET_IN_RE.exec(line);
      const duration = relative ? durationMs(relative[1]) : null;
      if (duration !== null && duration > 0 && duration <= MAX_RESET_AHEAD_MS) {
        until = now + duration + RESET_GRACE_MS;
      }
    }
    if (!until) {
      until = now + readDefaultCooldownMinutes(configPath) * 60_000;
    }
    return { until, reason: trimReason(line) };
  }
  return null;
}

// Keep defaults narrow: these are actual failed worker diagnostics, not model-name telemetry.
const MODEL_ERROR_PATTERNS = ['requires a newer version of Codex', 'issue with the selected model'];
const TRANSIENT_MODEL_ERROR = /(?:\b(?:5\d\d|429)\b|\b(?:too many requests|rate_limit(?:_error)?|overloaded(?:_error)?|service unavailable|ECONN\w+|ENOTFOUND|EAI_AGAIN|EPIPE|ETIMEDOUT|timeout|timed out|max_duration|stalled|network|fetch failed|socket hang up)\b)/i;

/** Called only for a failed, non-auth, non-aborted exit; usage limits retain their own rule. */
export function detectModelError(lines: string[], now = Date.now(), configPath = defaultConfigPath(),
                                 onWarn: (message: string) => void = defaultWarn): { until: number; reason: string } | null {
  const patterns: (string | RegExp)[] = MODEL_ERROR_PATTERNS.map(p => p.toLowerCase());
  let minutes = DEFAULT_COOLDOWN_MINUTES;
  let policy: any = {};
  try { policy = JSON.parse(fs.readFileSync(configPath, 'utf8'))?.engine_policy || {}; }
  catch (err: any) {
    if (err.code !== 'ENOENT') onWarn('Cannot read model-error policy; using defaults');
  }
  const configured = policy.model_error_cooldown_minutes;
  if (configured !== undefined) {
    if (typeof configured === 'number' && Number.isFinite(configured) && configured > 0
        && Number.isFinite(now + configured * 60_000) && now + configured * 60_000 <= 8.64e15) minutes = configured;
    else onWarn('Invalid model_error_cooldown_minutes; using 30 minutes');
  }
  const extra = policy.model_error_patterns;
  if (extra !== undefined && !Array.isArray(extra)) onWarn('Invalid model_error_patterns: expected an array; ignored');
  if (Array.isArray(extra)) extra.forEach((entry, i) => {
    try {
      if (typeof entry !== 'string' || !entry.trim() || entry.length > 500) throw new Error('invalid entry');
      const value = entry.trim();
      if (value.startsWith('^')) {
        if (!value.endsWith('$')) throw new Error('regex must be anchored at both ends');
        patterns.push(new RegExp(value, 'i'));
      } else patterns.push(value.toLowerCase());
    } catch { onWarn(`Invalid model_error_patterns[${i}]; ignored (use a nonempty substring or ^regex$)`); }
  });
  const diagnostics = lines.filter(line => !line.includes('[claude-code:unrecognized_model]'));
  // A broad configured pattern must not turn a transient/usage failure into a model bench.
  if (diagnostics.some(line => TRANSIENT_MODEL_ERROR.test(line) || isUsageLimitLine(line))) return null;
  for (const raw of diagnostics.slice().reverse()) {
    const line = raw.replace(/^\[ERR\]\s+|^❌\s+/, '').trim();
    if (patterns.some(pattern => typeof pattern === 'string' ? line.toLowerCase().includes(pattern) : pattern.test(line))) {
      return { until: now + minutes * 60_000, reason: trimReason(`model error: ${line}`) };
    }
  }
  return null;
}

export function cooldownKey(badge: Pick<ModelBadge, 'provider' | 'model'> | string): string {
  return typeof badge === 'string' ? badge : `${badge.provider || 'a'}/${badge.model}`;
}

export class ModelCooldowns {
  private stateDir: string;
  private filePath: string;
  private loadedMtimeMs = -1;
  private cached: Record<string, CooldownEntry> = {};
  private onWarn: (message: string) => void;

  constructor(
    stateDir: string = santaworkHome(),
    onWarn: (message: string) => void = defaultWarn,
  ) {
    this.stateDir = stateDir;
    this.filePath = path.join(stateDir, 'model-cooldowns.json');
    this.onWarn = onWarn;
  }

  private refreshIfDirty() {
    let mtime = -2;
    try { mtime = fs.statSync(this.filePath).mtimeMs; } catch {
      this.cached = {};
      this.loadedMtimeMs = -2;
      return;
    }
    if (mtime === this.loadedMtimeMs) return;
    this.cached = this.readRawModels();
    this.loadedMtimeMs = mtime;
  }

  private readRawModels(): Record<string, CooldownEntry> {
    try {
      const raw = JSON.parse(fs.readFileSync(this.filePath, 'utf8'));
      if (!raw || typeof raw !== 'object' || !raw.models || typeof raw.models !== 'object' || Array.isArray(raw.models)) {
        return {};
      }
      const out: Record<string, CooldownEntry> = {};
      for (const [k, v] of Object.entries<any>(raw.models)) {
        if (!v || typeof v !== 'object') continue;
        const until = Number(v.until);
        const since = Number(v.since);
        if (!Number.isFinite(until)) continue;
        out[k] = {
          until,
          since: Number.isFinite(since) ? since : until,
          reason: typeof v.reason === 'string' ? trimReason(v.reason) : '',
          pipeline_id: typeof v.pipeline_id === 'string' ? v.pipeline_id : null,
          task_id: typeof v.task_id === 'string' ? v.task_id : null,
        };
      }
      return out;
    } catch {
      return {};
    }
  }

  public active(now = Date.now()): Record<string, CooldownEntry> {
    this.refreshIfDirty();
    const nowSec = now / 1000;
    const out: Record<string, CooldownEntry> = {};
    for (const [k, entry] of Object.entries(this.cached)) {
      if (entry.until > nowSec) out[k] = entry;
    }
    return out;
  }

  public isBenched(badge: Pick<ModelBadge, 'provider' | 'model'> | string, now = Date.now()): boolean {
    const key = cooldownKey(badge);
    const active = this.active(now);
    return key in active;
  }

  public bench(
    badge: Pick<ModelBadge, 'provider' | 'model'>,
    untilMsOrSec: number,
    reason: string,
    ctx: { pipelineId?: string | null; taskId?: string | null; now?: number; exactModel?: boolean } = {},
  ): void {
    const nowMs = ctx.now ?? Date.now();
    const nowSec = nowMs / 1000;
    // Accept either ms epoch (> 1e11) or seconds float
    const untilSec = untilMsOrSec > 1e11 ? untilMsOrSec / 1000 : untilMsOrSec;
    const keys = badge.provider === 'agy' && !ctx.exactModel
      ? agyCooldownKeys(badge)
      : [cooldownKey(badge)];
    const current = this.readRawModels();
    const pruned: Record<string, CooldownEntry> = {};
    for (const [k, v] of Object.entries(current)) {
      if (v.until > nowSec) pruned[k] = v;
    }
    const existingEntries = keys.map(key => pruned[key]).filter((entry): entry is CooldownEntry => !!entry);
    const existing = existingEntries[0];
    const entry: CooldownEntry = {
      until: Math.max(untilSec, ...existingEntries.map(value => value.until)),
      since: existingEntries.length ? Math.min(...existingEntries.map(value => value.since)) : nowSec,
      reason: trimReason(reason),
      pipeline_id: ctx.pipelineId ?? existing?.pipeline_id ?? null,
      task_id: ctx.taskId ?? existing?.task_id ?? null,
    };
    for (const key of keys) pruned[key] = entry;
    this.writeModels(pruned);
  }

  public release(keyOrBadge: Pick<ModelBadge, 'provider' | 'model'> | string, now = Date.now()): void {
    const key = cooldownKey(keyOrBadge);
    const provider = typeof keyOrBadge === 'string'
      ? keyOrBadge.split('/', 1)[0]
      : keyOrBadge.provider;
    const keys = provider === 'agy'
      ? agyCooldownKeys({ provider: 'agy', model: typeof keyOrBadge === 'string'
        ? keyOrBadge.split('/').slice(1).join('/')
        : keyOrBadge.model })
      : [key];
    const released = new Set(keys);
    const nowSec = now / 1000;
    const current = this.readRawModels();
    const pruned: Record<string, CooldownEntry> = {};
    for (const [k, v] of Object.entries(current)) {
      if (!released.has(k) && v.until > nowSec) pruned[k] = v;
    }
    this.writeModels(pruned);
  }

  private writeModels(models: Record<string, CooldownEntry>): void {
    try {
      fs.mkdirSync(this.stateDir, { recursive: true });
      const payload: CooldownFile = { v: 1, models };
      const tmp = `${this.filePath}.${process.pid}.${Math.random().toString(36).slice(2, 8)}.tmp`;
      fs.writeFileSync(tmp, JSON.stringify(payload));
      fs.renameSync(tmp, this.filePath);
      this.cached = models;
      try { this.loadedMtimeMs = fs.statSync(this.filePath).mtimeMs; } catch { this.loadedMtimeMs = -1; }
    } catch (err: any) {
      if (warned) return;
      warned = true;
      this.onWarn(`model cooldowns: ${err?.message || err}`);
    }
  }
}

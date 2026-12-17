import { bootstrapConfig, santaworkHome } from './configBootstrap';
import * as fs from 'fs';
import * as path from 'path';
import { CustomProviderConfig, ModelBadge } from '../types';
import { DefaultSwarmCli, parseDefaultSwarmCli, resolveEffectiveDefaultCli, stripEffortSuffix } from './cliBackends';
import { CooldownEntry, cooldownKey, ModelCooldowns } from './modelCooldown';

/**
 * ModelRouter — single source of truth for "which model does a worker get".
 *
 * Reads config/santawork.json; each pool has its own pick rule and effort rule:
 *   mode_routes.fast.rotation   → plain round-robin: equal turns across the eligible entries in config order
 *                                 (any `weight` key is ignored), effort = mode_routes.fast.effort (low|medium|high,
 *                                 default low). The cursor is persisted per scope.
 *   mode_routes.pinned.cards    → pinned: uniform random draw per job card, avoiding recently failed models
 *                                 across tasks/pipelines. Relays draw from untried models inside
 *                                 that card and never fall back to fast. Effort comes from the task/spec
 *                                 (low|medium|high, default medium). Legacy `mode_routes.pinned.jobs` maps
 *                                 still load as one card per job.
 *   mode_routes.enabled         → which pools SantaClaude may use; pinned is ALWAYS enabled, fast can be toggled
 *                                 on/off; absent = ["pinned","fast"].
 *
 * Every pool stores agy/muse model ids as BASE names without an effort suffix; loading strips any legacy
 * -minimal|-low|-medium|-high|-xhigh|-max suffix and collapses duplicate variants within a pool/card.
 */
export type PoolMode = 'fast' | 'pinned';
export const POOL_EFFORTS = ['low', 'medium', 'high'] as const;
export type PoolEffort = typeof POOL_EFFORTS[number];

/** Strict priority when a requested pool is disabled or nothing was requested (the operator's choice). */
export const MODE_PRIORITY: readonly PoolMode[] = ['pinned', 'fast'];
/** `mode_routes.enabled` absent or unusable: pinned (always on) + fast. */
export const DEFAULT_ENABLED: readonly PoolMode[] = ['pinned', 'fast'];
export const JOB_NAME_RE = /^[a-z0-9][a-z0-9_-]{0,31}$/;
export const MAX_JEV_JOB_NAMES = 254;
export const PINNED_RECENT_FAILURE_TTL_MS = 10 * 60_000;
/** custom_providers.id: a stable slug; the native CLIs' provider ids are reserved. */
export const CUSTOM_PROVIDER_ID_RE = /^[a-z0-9][a-z0-9_-]{0,39}$/;
export const RESERVED_PROVIDER_IDS: readonly string[] = ['agy', 'muse', 'claude', 'codex'];

interface PoolEntry extends ModelBadge {
  weight: number;
}

interface PoolState {
  /** fast round-robin: index into the configured fast list where the next search starts */
  cursor: number;
  turns: number;
}

export interface PinnedCardName {
  name: string;
  description: string;
}

export interface PinnedCard {
  index: number;
  title: string;
  /** title if non-empty, else first job name, else "card N" (deduplicated as "label (2)" across cards) */
  label: string;
  description: string;
  names: PinnedCardName[];
  models: ModelBadge[];
}

export interface PinnedConfig {
  /** unique job names in card/name order */
  jobs: string[];
  /** cards in config order */
  cards: PinnedCard[];
  defaultJob: string | null;
  /** card label used by Agent Mail boss sessions (mode_routes.pinned.default_boss) */
  defaultBoss: string | null;
  jev: boolean;
  /** name → option text (name.description || card.description || name) */
  descriptions: Record<string, string>;
  /** name → winning card label */
  nameToCard: Record<string, string>;
  /** job names that appeared more than once across cards */
  duplicateNames: string[];
  /** warnings collected while loading pinned cards */
  warnings: string[];
}

export interface RouterOptions {
  env?: NodeJS.ProcessEnv;
  /** uniform [0,1) source for pinned's uniform draws; Math.random in production */
  rng?: () => number;
}

export function isPoolEffort(val: unknown): val is PoolEffort {
  return typeof val === 'string' && (POOL_EFFORTS as readonly string[]).includes(val);
}

export class ModelRouter {
  private fast: PoolEntry[] = [];
  private fastEffortVal: PoolEffort = 'low';
  private cards: PinnedCard[] = [];
  private labelToCardMap = new Map<string, PinnedCard>();
  private nameToCardMap = new Map<string, PinnedCard>();
  private jobs = new Map<string, PoolEntry[]>();
  private pinnedCfg: PinnedConfig = {
    jobs: [], cards: [], defaultJob: null, defaultBoss: null, jev: false,
    descriptions: {}, nameToCard: {}, duplicateNames: [], warnings: [],
  };
  private loadWarnings: string[] = [];
  private enabledModes: PoolMode[] = [...DEFAULT_ENABLED];
  private stateDir: string;
  private configPath: string;
  private readonly env: NodeJS.ProcessEnv;
  private configuredDefaultCli: DefaultSwarmCli = 'maki';
  private effectiveDefaultCli: DefaultSwarmCli = 'maki';
  private customProviderMap = new Map<string, CustomProviderConfig>();
  private loadedMtimeMs = -1;
  private rng: () => number;
  private pinnedFailureTtlMs = PINNED_RECENT_FAILURE_TTL_MS;
  private pinnedFailureSignature: string | null = null;
  private pinnedFailureCache: Record<string, number> = {};
  public cooldowns: ModelCooldowns & ((now?: number) => Record<string, CooldownEntry>);
  public lastPickUsedBenched = false;

  constructor(configPath: string, stateDir: string = santaworkHome(),
              opts: RouterOptions = {}) {
    this.stateDir = stateDir;
    this.configPath = configPath;
    this.env = opts.env ?? process.env;
    this.rng = opts.rng ?? Math.random;
    fs.mkdirSync(stateDir, { recursive: true });
    const store = new ModelCooldowns(stateDir);
    const fn = ((now = Date.now()) => store.active(now)) as ModelCooldowns & ((now?: number) => Record<string, CooldownEntry>);
    fn.active = store.active.bind(store);
    fn.bench = store.bench.bind(store);
    fn.release = store.release.bind(store);
    fn.isBenched = store.isBenched.bind(store);
    this.cooldowns = fn;
    this.refreshIfDirty();
  }

  /** Replace the RNG behind random pool draws (tests seed it; production keeps Math.random). */
  public setRng(rng: () => number) { this.rng = rng; }

  /** Reload the pools if config/santawork.json changed on disk since the last load. */
  private refreshIfDirty() {
    bootstrapConfig(this.configPath);
    let mtime = -2;
    try { mtime = fs.statSync(this.configPath).mtimeMs; } catch { /* missing file → load() keeps empty pools */ }
    if (mtime === this.loadedMtimeMs) return;
    this.load(this.configPath);
    this.loadedMtimeMs = mtime;
  }

  private load(configPath: string) {
    let raw: any = {};
    try { raw = JSON.parse(fs.readFileSync(configPath, 'utf8')); } catch { /* keep empty */ }
    const avoidMinutes = raw.engine_policy?.pinned_failure_avoid_minutes;
    this.pinnedFailureTtlMs = typeof avoidMinutes === 'number' && Number.isFinite(avoidMinutes) && avoidMinutes > 0
      ? avoidMinutes * 60_000 : PINNED_RECENT_FAILURE_TTL_MS;
    this.pinnedFailureSignature = null; // a live TTL edit may reactivate entries pruned from the cache
    const rawCli: DefaultSwarmCli = parseDefaultSwarmCli(raw.engine_policy?.default_cli);
    const resolved = resolveEffectiveDefaultCli(rawCli, this.env);
    this.configuredDefaultCli = rawCli;
    this.effectiveDefaultCli = resolved.cli;
    const warnings: string[] = [];
    const warn = (msg: string) => {
      warnings.push(msg);
    };

    this.customProviderMap.clear();
    for (const cp of (Array.isArray(raw.custom_providers) ? raw.custom_providers : [])) {
      const id = typeof cp?.id === 'string' ? cp.id : '';
      if (!CUSTOM_PROVIDER_ID_RE.test(id) || RESERVED_PROVIDER_IDS.includes(id)) {
        warn(`skipped custom provider "${id || '?'}" (invalid id; reserved: ${RESERVED_PROVIDER_IDS.join(', ')})`);
        continue;
      }
      if (typeof cp?.base_url !== 'string' || !cp.base_url) {
        warn(`skipped custom provider "${id}" (missing base_url)`);
        continue;
      }
      if (cp.enabled !== false) this.customProviderMap.set(id, cp as CustomProviderConfig);
    }

    const rawFastEffort = raw.mode_routes?.fast?.effort;
    if (rawFastEffort === undefined || rawFastEffort === null || rawFastEffort === '') {
      this.fastEffortVal = 'low';
    } else if (isPoolEffort(rawFastEffort)) {
      this.fastEffortVal = rawFastEffort;
    } else {
      warn(`mode_routes.fast.effort ("${rawFastEffort}") invalid (expected low|medium|high); defaulting to low`);
      this.fastEffortVal = 'low';
    }

    // Native CLIs and configured custom providers keep their id; nothing collapses to a gateway alias.
    const toEntry = (r: any, defEffort: ModelBadge['effort']): PoolEntry => {
      const provider = typeof r?.provider === 'string' && r.provider ? r.provider : 'a';
      const isNative = RESERVED_PROVIDER_IDS.includes(provider);
      const model = stripEffortSuffix(provider, String(r.model));
      return {
        provider,
        model,
        effort: defEffort,
        backend: isNative ? 'direct' : 'custom',
        weight: 1,
      };
    };

    const usable = (list: any, defEffort: ModelBadge['effort'], scopeLabel: string): PoolEntry[] => {
      const seen = new Set<string>();
      const out: PoolEntry[] = [];
      for (const r of (Array.isArray(list) ? list : [])) {
        if (!r?.model) continue;
        const entry = toEntry(r, defEffort);
        const key = cooldownKey(entry);
        if (seen.has(key)) {
          warn(`collapsed duplicate model ${key} in ${scopeLabel} (kept first)`);
          continue;
        }
        seen.add(key);
        out.push(entry);
      }
      return out;
    };

    // fast ignores any leftover `weight` key: every entry gets an equal turn at mode_routes.fast.effort (default low)
    this.fast = usable(raw.mode_routes?.fast?.rotation, this.fastEffortVal, 'fast pool');

    // pinned: cards array (or legacy jobs + job_descriptions map); no fallback to another pool
    const p = raw.mode_routes?.pinned || {};
    this.jobs = new Map();
    this.labelToCardMap = new Map();
    this.nameToCardMap = new Map();
    this.cards = [];
    const pinnedWarnings: string[] = [];
    const warnPinned = (msg: string) => {
      warnings.push(msg);
      pinnedWarnings.push(msg);
    };

    let rawCards: any[] = [];
    if (Array.isArray(p.cards)) {
      rawCards = p.cards;
    } else if (p.jobs && typeof p.jobs === 'object' && !Array.isArray(p.jobs)) {
      const descRaw = p.job_descriptions && typeof p.job_descriptions === 'object' ? p.job_descriptions : {};
      for (const [job, list] of Object.entries<any>(p.jobs)) {
        if (!JOB_NAME_RE.test(job)) continue;
        rawCards.push({
          title: job,
          description: '',
          names: [{ name: job, description: typeof descRaw[job] === 'string' ? descRaw[job].slice(0, 300) : '' }],
          models: Array.isArray(list) ? list : [],
        });
      }
    }

    const jobNames: string[] = [];
    const descriptions: Record<string, string> = {};
    const nameToCardLabel: Record<string, string> = {};
    const duplicateNames = new Set<string>();
    const firstSeenCard = new Map<string, string>();
    const usedLabels = new Set<string>();

    rawCards.forEach((c: any, idx: number) => {
      const title = typeof c?.title === 'string' ? c.title.trim().slice(0, 60) : '';
      const cardDesc = typeof c?.description === 'string' ? c.description.trim().slice(0, 300) : '';
      const rawNames = Array.isArray(c?.names) ? c.names : [];
      const parsedNames: PinnedCardName[] = [];
      for (const n of rawNames) {
        const nameStr = typeof n === 'string' ? n : (typeof n?.name === 'string' ? n.name : '');
        if (!JOB_NAME_RE.test(nameStr)) continue;
        const nameDesc = typeof n === 'object' && typeof n?.description === 'string' ? n.description.trim().slice(0, 300) : '';
        parsedNames.push({ name: nameStr, description: nameDesc });
      }
      const baseLabel = title || parsedNames[0]?.name || `card ${idx + 1}`;
      let label = baseLabel;
      if (usedLabels.has(label)) {
        let n = 2;
        while (usedLabels.has(`${baseLabel} (${n})`)) n += 1;
        label = `${baseLabel} (${n})`;
      }
      usedLabels.add(label);
      const entries = usable(c?.models, 'medium', `pinned card "${label}"`);
      const card: PinnedCard = {
        index: idx,
        title,
        label,
        description: cardDesc,
        names: parsedNames,
        models: entries.map(e => this.strip(e)),
      };
      this.cards.push(card);
      this.labelToCardMap.set(label, card);

      if (parsedNames.length === 0) {
        warnPinned(`pinned card "${label}" has no job names (unreachable)`);
      }
      if (entries.length === 0) {
        warnPinned(`pinned card "${label}" has no models`);
      }

      for (const nObj of parsedNames) {
        if (firstSeenCard.has(nObj.name)) {
          const winner = firstSeenCard.get(nObj.name)!;
          duplicateNames.add(nObj.name);
          warnPinned(`duplicate job name "${nObj.name}" in card "${label}" (first card "${winner}" wins)`);
          continue;
        }
        firstSeenCard.set(nObj.name, label);
        jobNames.push(nObj.name);
        descriptions[nObj.name] = nObj.description || cardDesc || nObj.name;
        nameToCardLabel[nObj.name] = label;
        this.jobs.set(nObj.name, entries);
        this.nameToCardMap.set(nObj.name, card);
      }
    });

    this.loadWarnings = warnings;
    this.pinnedCfg = {
      jobs: jobNames,
      cards: this.cards,
      defaultJob: typeof p.default_job === 'string' && this.jobs.has(p.default_job) ? p.default_job : null,
      defaultBoss: typeof p.default_boss === 'string' && this.labelToCardMap.has(p.default_boss) ? p.default_boss : null,
      jev: p.jev === true,
      descriptions,
      nameToCard: nameToCardLabel,
      duplicateNames: [...duplicateNames],
      warnings: pinnedWarnings,
    };

    const en = raw.mode_routes?.enabled;
    if (Array.isArray(en)) {
      this.enabledModes = en.includes('fast') ? ['pinned', 'fast'] : ['pinned'];
    } else {
      this.enabledModes = [...DEFAULT_ENABLED];
    }
  }

  /** The configured entries backing a mode (pinned: the card models for the given job name; no job → empty). */
  private list(mode: PoolMode, job?: string | null): PoolEntry[] {
    if (mode === 'pinned') return (job && this.jobs.get(job)) || [];
    return this.fast;
  }

  /** Custom providers configured in santawork.json (custom_providers), in config order. */
  public customProviders(): CustomProviderConfig[] {
    this.refreshIfDirty();
    return [...this.customProviderMap.values()];
  }

  public customProvider(id: string): CustomProviderConfig | null {
    this.refreshIfDirty();
    return this.customProviderMap.get(id) || null;
  }

  /** The old 9router claude-* deny-list is gone: every configured model is launchable. */
  public cliUsable(_model: string, _provider = '', _defaultCli?: DefaultSwarmCli): boolean {
    return true;
  }

  /** Effective default CLI after binary fallbacks. */
  public effectiveDefaultCliMode(): DefaultSwarmCli {
    this.refreshIfDirty();
    return this.effectiveDefaultCli;
  }

  /** Effective effort for the fast pool (`mode_routes.fast.effort`, default `'low'`). Read live. */
  public fastEffort(): PoolEffort {
    this.refreshIfDirty();
    return this.fastEffortVal;
  }

  /** Warnings collected when loading config/santawork.json (collapsed variants, duplicate job names, etc.). */
  public warnings(): string[] {
    this.refreshIfDirty();
    return [...this.loadWarnings];
  }

  /** Look up the winning card for a pinned job name. */
  public cardForJob(job?: string | null): PinnedCard | null {
    this.refreshIfDirty();
    return (job && this.nameToCardMap.get(job)) || null;
  }

  /** Look up a pinned card by its unique label (used for default_boss). */
  public cardForLabel(label?: string | null): PinnedCard | null {
    this.refreshIfDirty();
    return (label && this.labelToCardMap.get(label)) || null;
  }

  /** Format job names grouped by card for unknown-job error messages. */
  public jobsGroupedByCard(): string {
    this.refreshIfDirty();
    const groups = this.cards
      .filter(c => c.names.length > 0)
      .map(c => `${c.label}: ${c.names.map(n => n.name).join(', ')}`);
    return groups.length ? groups.join('; ') : '(none configured)';
  }

  /** Pools SantaClaude may use right now, in priority order (pinned > fast; pinned is always on). Read live. */
  public enabled(): PoolMode[] {
    this.refreshIfDirty();
    return [...this.enabledModes];
  }

  /** mode_routes.pinned: cards, job names, default job, Jev switch and descriptions. Read live. */
  public pinnedConfig(): PinnedConfig {
    this.refreshIfDirty();
    return {
      ...this.pinnedCfg,
      jobs: [...this.pinnedCfg.jobs],
      cards: this.pinnedCfg.cards.map(c => ({
        ...c,
        names: c.names.map(n => ({ ...n })),
        models: c.models.map(m => ({ ...m })),
      })),
      descriptions: { ...this.pinnedCfg.descriptions },
      nameToCard: { ...this.pinnedCfg.nameToCard },
      duplicateNames: [...this.pinnedCfg.duplicateNames],
      warnings: [...this.pinnedCfg.warnings],
    };
  }

  /** Configured entries for a mode, before cooldown filtering. */
  public allPool(mode: PoolMode, job?: string | null): ModelBadge[] {
    this.refreshIfDirty();
    return this.list(mode, job).map(e => this.strip(e));
  }

  public pool(mode: PoolMode, job?: string | null): ModelBadge[] {
    this.refreshIfDirty();
    const raw = this.list(mode, job);
    const active = this.cooldowns.active();
    const unbenched = raw.filter(e => !(cooldownKey(e) in active));
    return (unbenched.length ? unbenched : raw).map(e => this.strip(e));
  }

  /** Configured weights in pool order (display). Fast and pinned entries count 1 each. */
  public weights(mode: PoolMode, job?: string | null): number[] {
    this.refreshIfDirty();
    return this.list(mode, job).map(() => 1);
  }

  /** Active cooldown map (for display/status). */
  public activeCooldowns(now = Date.now()): Record<string, CooldownEntry> {
    return this.cooldowns.active(now);
  }

  private pinnedFailureKey(badge: Pick<ModelBadge, 'provider' | 'model'> | string): string {
    if (typeof badge === 'string') return badge;
    const provider = badge.provider || 'a';
    return cooldownKey({ provider, model: stripEffortSuffix(provider, badge.model) });
  }

  private pinnedFailurePath(): string {
    return path.join(this.stateDir, 'pinned-recent-failures.json');
  }

  /** Read afresh before mutations, preserving other workers' failures; malformed state fails open. */
  private readPinnedFailures(now: number): Record<string, number> {
    try {
      const raw = JSON.parse(fs.readFileSync(this.pinnedFailurePath(), 'utf8'));
      if (raw?.v !== 1 || !raw.models || typeof raw.models !== 'object' || Array.isArray(raw.models)) return {};
      return Object.fromEntries(Object.entries(raw.models).filter(([, ts]) =>
        typeof ts === 'number' && Number.isFinite(ts) && now - ts < this.pinnedFailureTtlMs)) as Record<string, number>;
    } catch { return {}; }
  }

  private writePinnedFailures(models: Record<string, number>, now: number): void {
    const tmp = `${this.pinnedFailurePath()}.${process.pid}.${Math.random().toString(36).slice(2)}.tmp`;
    try {
      const active = Object.fromEntries(Object.entries(models).filter(([, ts]) => now - ts < this.pinnedFailureTtlMs));
      fs.mkdirSync(this.stateDir, { recursive: true });
      fs.writeFileSync(tmp, JSON.stringify({ v: 1, models: active }));
      fs.renameSync(tmp, this.pinnedFailurePath());
    } catch { /* best-effort avoidance must never prevent dispatch */ }
    finally {
      this.pinnedFailureSignature = null;
      try { fs.unlinkSync(tmp); } catch { /* renamed or never created */ }
    }
  }

  /** Soft avoidance only: does not bench a model or alter model-cooldowns.json. */
  public recordPinnedFailure(badge: Pick<ModelBadge, 'provider' | 'model'> | string, now = Date.now()): void {
    this.refreshIfDirty();
    const models = this.readPinnedFailures(now);
    models[this.pinnedFailureKey(badge)] = now;
    this.writePinnedFailures(models, now);
  }

  /** A successful attempt makes the base model immediately eligible for random pinned draws again. */
  public clearPinnedFailure(badge: Pick<ModelBadge, 'provider' | 'model'> | string, now = Date.now()): void {
    this.refreshIfDirty();
    const models = this.readPinnedFailures(now);
    const key = this.pinnedFailureKey(badge);
    if (!(key in models)) return;
    delete models[key];
    this.writePinnedFailures(models, now);
  }

  /** Active recent failures shared across tasks/processes; inode detects same-ms atomic replacements. */
  public recentPinnedFailures(now = Date.now()): Record<string, number> {
    this.refreshIfDirty();
    let signature: string;
    try {
      const st = fs.statSync(this.pinnedFailurePath());
      signature = `${st.ino}:${st.mtimeMs}:${st.size}`;
    } catch {
      this.pinnedFailureSignature = null;
      this.pinnedFailureCache = {};
      return {};
    }
    if (signature !== this.pinnedFailureSignature) {
      this.pinnedFailureCache = this.readPinnedFailures(now);
      this.pinnedFailureSignature = signature;
    }
    return Object.fromEntries(Object.entries(this.pinnedFailureCache).filter(([, ts]) => now - ts < this.pinnedFailureTtlMs));
  }

  /** Uniform draw, preferring fresh models; when all failed, avoid the latest failure(s) if possible. */
  public pickPinnedCandidate<T extends Pick<ModelBadge, 'provider' | 'model'>>(cands: T[], now = Date.now()): T {
    if (cands.length === 1) return cands[0];
    const recent = this.recentPinnedFailures(now);
    const fresh = cands.filter(e => !(this.pinnedFailureKey(e) in recent));
    let pool = fresh;
    if (!fresh.length) {
      const maxTs = Math.max(...cands.map(e => recent[this.pinnedFailureKey(e)] ?? -Infinity));
      const withoutLatest = cands.filter(e => (recent[this.pinnedFailureKey(e)] ?? -Infinity) < maxTs);
      pool = withoutLatest.length ? withoutLatest : cands;
    }
    const idx = Math.min(pool.length - 1, Math.floor(Math.max(0, this.rng()) * pool.length));
    return pool[idx];
  }

  private statePath(mode: PoolMode, scope: string) {
    const safe = scope.replace(/[^a-z0-9_-]/gi, '_').slice(0, 80);
    return path.join(this.stateDir, `pool-${mode}-${safe}.json`);
  }

  private readState(mode: PoolMode, scope: string): PoolState {
    try {
      const st = JSON.parse(fs.readFileSync(this.statePath(mode, scope), 'utf8'));
      return { cursor: Number.isInteger(st?.cursor) && st.cursor >= 0 ? st.cursor : 0, turns: Number(st?.turns) || 0 };
    } catch { return { cursor: 0, turns: 0 }; }
  }

  private writeState(mode: PoolMode, scope: string, st: PoolState) {
    const p = this.statePath(mode, scope);
    const tmp = `${p}.${process.pid}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(st));
    fs.renameSync(tmp, p); // atomic
  }

  /** Eligible entries, minus benched ones unless every eligible entry is benched. */
  private candidates(list: PoolEntry[], eligible?: (badge: ModelBadge) => boolean): PoolEntry[] {
    const elig = list.filter(e => !eligible || eligible(this.strip(e)));
    const active = this.cooldowns.active();
    const unbenched = elig.filter(e => !(cooldownKey(e) in active));
    return unbenched.length ? unbenched : elig;
  }

  /** Fast round-robin: first candidate at or after the cursor, in config order (wrapping). */
  private rrIndex(cands: Set<PoolEntry>, cursor: number): number {
    const n = this.fast.length;
    for (let k = 0; k < n; k++) {
      const i = (cursor + k) % n;
      if (cands.has(this.fast[i])) return i;
    }
    return -1;
  }

  /**
   * Peek without consuming a turn. fast: the round-robin's next entry.
   * pinned: null — random draws cannot be predicted.
   */
  public peek(mode: PoolMode, scope = 'default', job?: string | null): ModelBadge | null {
    this.refreshIfDirty();
    if (mode === 'pinned') return null;
    const cands = this.candidates(this.list(mode, job));
    if (!cands.length) return null;
    const i = this.rrIndex(new Set(cands), this.readState(mode, scope).cursor % this.fast.length);
    return i >= 0 ? this.strip(this.fast[i]) : null;
  }

  /** One pick under the pool's rule (see the class comment); null when nothing is eligible. */
  public next(mode: PoolMode, scope = 'default', eligible?: (badge: ModelBadge) => boolean,
              job?: string | null): ModelBadge | null {
    this.refreshIfDirty();
    const cands = this.candidates(this.list(mode, job), eligible);
    if (!cands.length) { this.lastPickUsedBenched = false; return null; }
    const active = this.cooldowns.active();
    this.lastPickUsedBenched = cands.every(e => cooldownKey(e) in active);
    if (mode === 'pinned') return this.strip(this.pickPinnedCandidate(cands));
    const st = this.readState(mode, scope);
    const i = this.rrIndex(new Set(cands), st.cursor % this.fast.length);
    st.cursor = (i + 1) % this.fast.length;
    st.turns += 1;
    this.writeState(mode, scope, st);
    return this.strip(this.fast[i]);
  }

  /**
   * Relay: the next model for a task whose `current` model failed (skips already-tried, ineligible and benched).
   *   fast   → next distinct entry after `current` in config order
   *   pinned → uniform draw among untried models of the SAME card, avoiding recent failures;
   *            null when the card is exhausted
   */
  public failover(mode: PoolMode, current: ModelBadge, tried: Set<string>,
                  eligible: (badge: ModelBadge) => boolean = () => true, job?: string | null): ModelBadge | null {
    const list = this.pool(mode, job);
    if (!list.length) return null;
    const open = (m: ModelBadge) => !tried.has(m.model) && eligible(m);
    if (mode === 'pinned') {
      const remaining = list.filter(open);
      return remaining.length ? this.pickPinnedCandidate(remaining) : null;
    }
    const i = Math.max(0, list.findIndex(m => m.model === current.model));
    for (let k = 1; k <= list.length; k++) {
      const cand = list[(i + k) % list.length];
      if (open(cand)) return cand;
    }
    return null;
  }

  /**
   * Manual rotate (/rotate, dashboard): skip the fast model that would be picked next by consuming one turn,
   * so the following dispatch lands on a different model. Only fast has a turn order to skip.
   */
  public rotate(mode: PoolMode = 'fast', scope = 'default'): { skipped: string | null; next: string | null } {
    if (mode !== 'fast') return { skipped: null, next: null };
    const skipped = this.next(mode, scope);
    const next = this.peek(mode, scope);
    return { skipped: skipped?.model || null, next: next?.model || null };
  }

  /** Reset persisted turn state for a scope (new pipeline / tests). */
  public reset(mode: PoolMode, scope = 'default') {
    try { fs.unlinkSync(this.statePath(mode, scope)); } catch {}
  }

  private strip(e: PoolEntry): ModelBadge {
    const { weight, ...b } = e;
    return b;
  }
}

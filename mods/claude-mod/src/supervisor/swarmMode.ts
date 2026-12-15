import { DEFAULT_ENABLED, MODE_PRIORITY, PoolMode } from './modelRouter';

/**
 * Which pool each swarm task draws from.
 *
 * 1. The REQUEST, fixed at launch (first hit wins):
 *      task "mode" (a task "job" implies pinned; "job" with mode fast is a launch error)
 *      > `--mode X` / `--mode=X` > spec top-level "mode"
 *      > no request (defaults to pinned so upstream implementation tasks are never silently demoted to fast).
 * 2. The POOL, resolved against the operator's ticks (mode_routes.enabled) at EVERY pick — the first one and every relay —
 *    by resolvePool(): pinned is ALWAYS enabled; fast can be toggled on/off. A requested pool that is enabled
 *    is used; a disabled fast request is remapped to pinned and the attempt log says so
 *    ("pool: pinned (requested fast, fast disabled)"); no request → pinned.
 * A value that is not fast|pinned is an error, never a silent fallback.
 */
export interface ModeTask {
  id: string;
  dependsOn: string[];
  /** in: the task's own spec "mode"; out: the pool it resolves to under the given ticks (launch-time view) */
  mode?: PoolMode;
  modeReason?: string;
  /** the request behind `mode` (null = nothing was requested); the runner re-resolves it at every pick */
  requestedMode?: PoolMode | null;
  /** "requested fast, fast disabled" when the ticks moved the task off its requested pool */
  poolRemap?: string;
  job?: string;
}

const MODES: readonly string[] = ['fast', 'pinned'];

export function parseMode(value: unknown, where: string): { mode?: PoolMode; error?: string } {
  if (value === undefined || value === null || value === '') return {};
  const v = String(value).trim().toLowerCase();
  return MODES.includes(v) ? { mode: v as PoolMode } : { error: `${where}: mode must be fast or pinned, got "${value}"` };
}

/** `--mode X` or `--mode=X`; a bare `--mode` with no value is an error too. */
export function modeFromArgs(args: string[]): { mode?: PoolMode; error?: string } {
  for (let i = 0; i < args.length; i++) {
    if (args[i] === '--mode') return args[i + 1] === undefined ? { error: '--mode needs fast or pinned' } : parseMode(args[i + 1], '--mode');
    if (args[i].startsWith('--mode=')) return parseMode(args[i].slice('--mode='.length), '--mode');
  }
  return {};
}

export interface PoolResolution {
  pool: PoolMode;
  /** set when the request could not be honoured, e.g. "requested fast, fast disabled" */
  remap?: string;
}

/** Pure: the pool a request lands in under the current ticks (pinned is always enabled). */
export function resolvePool(requested: PoolMode | null | undefined, enabled: readonly PoolMode[]): PoolResolution {
  const ticks: PoolMode[] = enabled.length
    ? (enabled.includes('pinned') ? [...enabled] : ['pinned', ...enabled])
    : [...DEFAULT_ENABLED];
  if (requested && ticks.includes(requested)) return { pool: requested };
  const pool = MODE_PRIORITY.find(m => ticks.includes(m)) || 'pinned';
  return requested ? { pool, remap: `requested ${requested}, ${requested} disabled` } : { pool };
}

/** "pool: pinned (requested fast, fast disabled)" — the log label of a resolution. */
export function poolLabel(r: PoolResolution): string {
  return r.remap ? `${r.pool} (${r.remap})` : r.pool;
}

/**
 * Fix each task's request (requestedMode + modeReason) and its launch-time pool under `enabled`.
 * A task's own `mode` going in is its spec "mode"; a task `job` without a mode requests pinned.
 */
export function assignModes(tasks: ModeTask[], explicit?: { mode: PoolMode; source: string },
                            enabled: readonly PoolMode[] = DEFAULT_ENABLED): void {
  for (const t of tasks) {
    let requested: PoolMode | null;
    if (t.mode) { requested = t.mode; t.modeReason = 'task mode in spec'; }
    else if (t.job) { requested = 'pinned'; t.modeReason = `task job ${t.job}`; }
    else if (explicit) { requested = explicit.mode; t.modeReason = explicit.source; }
    else { requested = null; t.modeReason = 'default'; }
    const r = resolvePool(requested, enabled);
    t.requestedMode = requested;
    t.mode = r.pool;
    t.poolRemap = r.remap;
  }
}

/** A task "job" only makes sense in the pinned pool: job + mode fast is a launch error. */
export function jobModeConflict(taskId: string, job: string | undefined, mode: PoolMode | undefined): string | null {
  return job && mode && mode !== 'pinned'
    ? `task ${taskId}: "job": "${job}" picks a pinned job category, but the task's mode is ${mode} — drop one of them`
    : null;
}

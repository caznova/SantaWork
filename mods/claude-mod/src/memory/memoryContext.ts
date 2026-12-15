import { childEnv } from '../supervisor/workerSecrets';
import { execSync } from 'child_process';
import * as path from 'path';
import { loadTemplate, santaCommand } from '../harness/harnessRuntime';

/**
 * Where this Claude process sits for SantaClaude memory policy.
 * Swarm workers get SANTA_SWARM / SANTA_ROLE / SANTA_PROJECT from the DAG runner;
 * an interactive session derives its project from the git repo (main checkout, not a worktree).
 */
export interface MemoryContext {
  origin: 'chat' | 'swarm';
  role?: string;
  project?: string;   // undefined → server uses "default"
}

/** Checkout folder → memory project id; dashboard/server.py PROJECT_ALIASES must stay identical. */
export const PROJECT_ALIASES: Record<string, string> = {};

export function normalizeProjectId(name: string): string {
  const cleaned = name.replace(/[^a-zA-Z0-9_-]/g, '_').replace(/^_+|_+$/g, '').toLowerCase();
  return PROJECT_ALIASES[cleaned] || cleaned || 'default';
}

/** Project id of the git repo containing cwd; linked worktrees resolve to their main repo. */
export function projectIdFor(cwd: string): string | undefined {
  try {
    const common = execSync('git rev-parse --path-format=absolute --git-common-dir', {
      cwd, env: childEnv(), stdio: ['ignore', 'pipe', 'ignore'], timeout: 3000,
    }).toString().trim();
    if (!common) return undefined;
    const repoRoot = path.basename(common) === '.git' ? path.dirname(common) : common;
    if (repoRoot === (process.env.HOME || '')) return undefined;
    return normalizeProjectId(path.basename(repoRoot));
  } catch {
    return undefined;
  }
}

export function memoryContext(cwd: string = process.cwd(), env: NodeJS.ProcessEnv = process.env): MemoryContext {
  if (env.SANTA_SWARM === '1') {
    return { origin: 'swarm', role: env.SANTA_ROLE || 'worker', project: env.SANTA_PROJECT || undefined };
  }
  return { origin: 'chat', project: projectIdFor(cwd) };
}

export type HarnessId = 'claude' | 'agy' | 'codex' | 'pi' | 'zcode';

export function detectHarness(env: NodeJS.ProcessEnv = process.env): HarnessId {
  switch (env.SANTA_HARNESS) {
    case 'claude': case 'agy': case 'codex': case 'pi': case 'zcode': return env.SANTA_HARNESS;
  }
  if (env.ANTIGRAVITY_CONVERSATION_ID) return 'agy';
  if (env.CODEX_THREAD_ID || env.CODEX_SESSION_ID) return 'codex';
  if (env.PI_SESSION_ID) return 'pi';
  if (env.ZCODE_SESSION_ID) return 'zcode';
  return 'claude';
}

/** The boss session that launched this process (Claude Code sets CLAUDE_CODE_SESSION_ID in tool subprocesses). */
export function parentSessionId(env: NodeJS.ProcessEnv = process.env): string {
  return env.CLAUDE_CODE_SESSION_ID || env.CLAUDE_SESSION_ID || env.ANTIGRAVITY_CONVERSATION_ID ||
    env.CODEX_THREAD_ID || env.CODEX_SESSION_ID || env.PI_SESSION_ID || env.ZCODE_SESSION_ID || '';
}

/**
 * Environment for a spawned worker. Claude Desktop runs its session with ANTHROPIC_BASE_URL=https://api.anthropic.com
 * and a host-scoped token; inherited by a child `claude`, those override the user's ~/.claude/settings.json gateway
 * (e.g. 9router) and the child fails with "Not logged in". If settings.json defines its own base URL, drop the
 * inherited pair so the child resolves auth from the user's settings like a normal terminal session would.
 */
export function workerBaseEnv(base: NodeJS.ProcessEnv = process.env, settingsPath?: string): NodeJS.ProcessEnv {
  const env = childEnv(base);
  for (const key of DASHBOARD_OWNER_KEYS) delete env[key];
  try {
    const p = settingsPath || require('path').join(base.HOME || '', '.claude', 'settings.json');
    const settingsEnv = JSON.parse(require('fs').readFileSync(p, 'utf8'))?.env || {};
    if (settingsEnv.ANTHROPIC_BASE_URL) {
      delete env.ANTHROPIC_BASE_URL;
    }
  } catch {}
  return env;
}

const DASHBOARD_OWNER_KEYS = ['SANTA_DASHBOARD_CHAT', 'SANTA_CHAT_SID'];

/** Swarm identity a worker carries (swarmEnv + SANTA_TASK_ID); dashboard/svc_chat.py SWARM_ENV_KEYS mirrors it. */
export const SWARM_ENV_KEYS = ['SANTA_SWARM', 'SANTA_ROLE', 'SANTA_PIPELINE_ID', 'SANTA_PARENT_SESSION', 'SANTA_PROJECT', 'SANTA_TASK_ID'];

/**
 * Env for a long-lived daemon (dashboard, supervisor, watcher) that a session hook may start. When a swarm
 * worker's SessionStart is the one that starts it, the daemon must not keep acting as that worker for its lifetime.
 */
export function daemonEnv(base: NodeJS.ProcessEnv = process.env): NodeJS.ProcessEnv {
  const env = childEnv(base);
  for (const k of [...SWARM_ENV_KEYS, ...DASHBOARD_OWNER_KEYS]) delete env[k];
  delete env.SANTA_WORKER_POLICY_INJECTED;
  return env;
}

/** Env handed to a swarm worker so its hooks and `remember` calls follow the swarm policy. */
export function swarmEnv(repoRoot: string, pipelineId: string, role = 'worker'): Record<string, string> {
  const project = projectIdFor(repoRoot);
  return {
    SANTA_SWARM: '1',
    SANTA_ROLE: role,
    SANTA_PIPELINE_ID: pipelineId,
    ...(parentSessionId() ? { SANTA_PARENT_SESSION: parentSessionId() } : {}),
    ...(project ? { SANTA_PROJECT: project } : {}),
  };
}

/** One-line, once-per-session instruction telling Claude how memory works for this process. */
export function memoryPolicyLine(mem: { origin: string; role?: string; project?: string }, opts?: { harness?: string }): string {
  const policy = loadTemplate('prompts').memoryPolicy;
  if (mem.origin === 'swarm') return policy.swarm;
  const cli = santaCommand();
  const where = mem.project ? policy.project.replace('{project}', () => mem.project) : policy.default;
  const skill_tail = policy.skillTail[!opts?.harness || opts.harness === 'claude' ? 'claude' : 'default'];
  return policy.boss.replace(/\{(where|cli|skill_tail)\}/g, (_: string, key: 'where' | 'cli' | 'skill_tail') => ({ where, cli, skill_tail })[key]);
}

// Gemma 2 re-eval retains z=2.5: development P/R/false injection 83.3/69.0/20%,
// held-out 91.9/63.0/16.7%. Absolute max(0.70, top1-0.05) held-out: 68.7/85.2/0%.
// Prefer precision + affine invariance; a 0.5-std gap changed no selections.
// At least 8 candidates: the largest possible population z is sqrt(n - 1).
export const RECALL_DEFAULTS = Object.freeze({
  limit: 20, timeoutMs: 3500, max: 3, minCandidates: 8, zMin: 2.5, maxGap: Infinity,
});

export interface RecallSelectionOptions {
  zMin?: number;
  maxGap?: number;   // maximum distance from the top score, in population standard deviations
}

/**
 * Select upper-tail outliers, not an absolute cosine threshold (embedders have different scales).
 * Positive affine score changes preserve the selection. A flat or undersized sample abstains;
 * tiny differences are normalized by range, not tested against an embedder-specific epsilon.
 * Outlier != relevant: this cannot recover a relevant memory ranked below noise. Re-evaluate
 * zMin after an embedder switch or store cleanup.
 */
export function selectRecall<T extends { score?: number }>(hits: readonly T[],
                                                         opts: RecallSelectionOptions = {}): T[] {
  const zMin = opts.zMin ?? RECALL_DEFAULTS.zMin;
  const maxGap = opts.maxGap ?? RECALL_DEFAULTS.maxGap;
  if (!Number.isFinite(zMin) || Number.isNaN(maxGap) || maxGap < 0) return [];
  const ranked = hits.filter(h => Number.isFinite(h.score)).sort((a, b) => b.score! - a.score!);
  if (ranked.length < RECALL_DEFAULTS.minCandidates) return [];
  const bottom = ranked[ranked.length - 1].score!;
  const range = ranked[0].score! - bottom;
  if (!(range > 0) || !Number.isFinite(range)) return [];
  const scores = ranked.map(h => (h.score! - bottom) / range);
  const mean = scores.reduce((sum, s) => sum + s, 0) / scores.length;
  const std = Math.sqrt(scores.reduce((sum, s) => sum + (s - mean) ** 2, 0) / scores.length);
  return ranked.filter((_, i) => (scores[i] - mean) / std >= zMin
    && (scores[0] - scores[i]) / std <= maxGap).slice(0, RECALL_DEFAULTS.max);
}

export function formatRecall(hits: { text: string; scope: string; project?: string | null; score?: number }[],
                             opts: RecallSelectionOptions = {}): string {
  const keep = selectRecall(hits, opts);
  if (keep.length === 0) return '';
  const lines = keep.map(h => `- (${h.scope === 'shared' ? 'shared' : h.project}) ${h.text}`);
  return `--- [SantaClaude Memory: approved, relevant to this turn] ---\n${lines.join('\n')}\n---`;
}

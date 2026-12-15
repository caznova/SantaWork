import { redactField } from './workerSecrets';
import * as fs from 'fs';
import * as path from 'path';
import { santaworkHome } from './configBootstrap';

/**
 * Permanent append-only ledger of settled model attempts: ~/.santawork/model-attempts.jsonl
 * (the same HOME-based state dir pipelineState uses).
 *
 * Why this exists: pool stats were impossible from what survived a run — pipeline state keeps only the FINAL
 * model per task, live_log is trimmed, and relay handoffs leave no record, so "which model got picked how
 * often, and how many errors did each have" could not be answered for any window. Every attempt appends one
 * line here when it settles (success, auth, relay, give-up, stall) and nothing ever
 * rewrites the file.
 *
 * The schema below is a CONTRACT with the dashboard's ledger reader: the keys, their order, and the meanings
 * of pick/outcome are fixed — add nothing, rename nothing. The one exception is the OPTIONAL trailing `jev`
 * key (pinned attempts while Jev picks job categories); readers that look keys up by name are unaffected.
 * 'aborted' ends outside the model (runner shutdown, an operator, or an outside signal): never a model failure.
 */
export interface AttemptEntry {
  /** epoch seconds (float) when the attempt's CLI was launched */
  ts_start: number;
  /** epoch seconds (float) when the attempt settled */
  ts_end: number;
  duration_ms: number;
  pipeline_id: string;
  pipeline: string;
  task_id: string;
  /** the pipeline's cwd (repo root) or null when unknown — never the task worktree */
  cwd: string | null;
  /** 1-based attempt number within the task */
  attempt: number;
  pool: 'fast' | 'pinned';
  /** how the model was chosen: first router.next draw, task.modelBadge pin, router.failover handoff,
      or a CLI-concurrency-cap swap before the attempt ran (dagRunner's skip loop) */
  pick: 'weighted' | 'pinned' | 'relay' | 'cli_cap';
  provider: string;
  model: string;
  effort: string | null;
  effort_source?: string | null;
  /** 'ok' exit 0 (a successful exit completes the task; the boss judges partial work from the report) ·
      'exit' non-zero exit · 'stalled' watchdog · 'auth' gateway/login path ·
      'aborted' ended outside the model, never a model failure */
  outcome: 'ok' | 'exit' | 'stalled' | 'auth' | 'aborted';
  exit_code: number | null;
  /** ≤300 chars: why it settled (why text + last error line, or the stall reason); null for clean success */
  reason: string | null;
  /** "<provider>/<model>" of the next attempt when this one handed off, else null */
  relay_to: string | null;
  /** OPTIONAL, present only on pinned attempts while mode_routes.pinned.jev is on: the task's Jev
      job pick line ("jev → rca (card: Root Cause, p=0.91, 324 ms)") or its fallback, plus structured Jev fields. */
  jev?: string;
  jev_name?: string;
  jev_card?: string;
  jev_p?: number | null;
  jev_ms?: number;
  jev_fallback?: string;
}

/** The ledger lives beside pipeline state in HOME's state dir. */
export const attemptsLedgerPath = () => path.join(santaworkHome(), 'model-attempts.jsonl');

const MAX_REASON = 300;
/** one warning per process: a broken ledger must not become log spam (TaskLogWriter's warn pattern) */
let warned = false;

const defaultWarn = (message: string) => console.warn(`🎅 SantaClaude: ${message}`);

/**
 * Append exactly one settled-attempt line: ONE fs.appendFileSync with O_APPEND and one write per line, so
 * concurrent runner processes never interleave a line, and truncating reason keeps every line well under 4 KB.
 *
 * Never throws into the runner — a ledger failure must never fail a task. On error, warn ONCE per process
 * through onWarn (the runner routes it into the task's live log, TaskLogWriter-style) and continue.
 */
export function recordAttempt(entry: AttemptEntry, onWarn: (message: string) => void = defaultWarn): void {
  try {
    const reason = entry.reason == null ? null
      : (entry.reason.length > MAX_REASON ? `${entry.reason.slice(0, MAX_REASON - 1)}…` : entry.reason);
    const file = attemptsLedgerPath();
    fs.mkdirSync(path.dirname(file), { recursive: true }); // a fresh HOME must get its state dir first
    // keys and their order are the reader contract: build the line explicitly, drop anything extra
    fs.appendFileSync(file, JSON.stringify({
      v: 1,
      ts_start: entry.ts_start,
      ts_end: entry.ts_end,
      duration_ms: Math.round(entry.duration_ms),
      pipeline_id: entry.pipeline_id,
      pipeline: entry.pipeline,
      task_id: entry.task_id,
      cwd: entry.cwd ?? null,
      attempt: entry.attempt,
      pool: entry.pool,
      pick: entry.pick,
      provider: entry.provider,
      model: entry.model,
      effort: entry.effort ?? null,
      effort_source: entry.effort_source ?? null,
      outcome: entry.outcome,
      exit_code: entry.exit_code ?? null,
      reason,
      relay_to: entry.relay_to ?? null,
      ...(typeof entry.jev === 'string' && entry.jev ? { jev: entry.jev.slice(0, MAX_REASON) } : {}),
      ...(typeof entry.jev_name === 'string' && entry.jev_name ? { jev_name: entry.jev_name } : {}),
      ...(typeof entry.jev_card === 'string' && entry.jev_card ? { jev_card: entry.jev_card } : {}),
      ...(typeof entry.jev_p === 'number' && Number.isFinite(entry.jev_p) ? { jev_p: entry.jev_p } : {}),
      ...(typeof entry.jev_ms === 'number' && Number.isFinite(entry.jev_ms) ? { jev_ms: Math.round(entry.jev_ms) } : {}),
      ...(typeof entry.jev_fallback === 'string' && entry.jev_fallback ? { jev_fallback: entry.jev_fallback.slice(0, MAX_REASON) } : {}),
    }, redactField) + '\n');
  } catch (err: any) {
    if (warned) return;
    warned = true;
    onWarn(`attempt ledger: ${err?.message || err}`);
  }
}

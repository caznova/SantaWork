import { redactWorkerSecrets } from './workerSecrets';
import * as fs from 'fs';
import { PipelineDoc, pipelineStatePath, runLogPath, sanitizeId, taskLogPath } from './pipelineState';

export const DEFAULT_WAIT_TIMEOUT_S = 43200; // 12 h
export const DEFAULT_WAIT_INTERVAL_MS = 2000;
/**
 * The launcher writes the first snapshot with ITS OWN pid and exits before the detached runner
 * rewrites the file with the runner's pid, so a dead pid right after launch is normal.
 * Require the state file to be untouched for >= 30 s before declaring the runner gone.
 * Overridable only for tests via env SANTA_WAIT_GONE_GRACE_MS.
 */
export const DEFAULT_GONE_GRACE_MS = 30000;

export const WAIT_USAGE = 'usage: wait <pipelineId> [<pipelineId> ...] [--any] [--timeout <seconds>] [--interval <ms>]';

const TERMINAL_STATUSES = new Set(['completed', 'failed', 'cancelled']);
const ACTIVE_STATUSES = new Set(['running', 'idle', 'queued']);

function goneGraceMs(): number {
  // Overridable only for tests (env SANTA_WAIT_GONE_GRACE_MS).
  const raw = process.env.SANTA_WAIT_GONE_GRACE_MS;
  if (raw !== undefined && raw !== '') {
    const n = Number(raw);
    if (Number.isFinite(n) && n >= 0) return n;
  }
  return DEFAULT_GONE_GRACE_MS;
}

function pidDead(pid: unknown): boolean {
  if (typeof pid !== 'number' || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return false;
  } catch (e: any) {
    return e?.code === 'ESRCH';
  }
}

export function formatDuration(ms: number | undefined): string {
  const totalSec = Math.max(0, Math.round((ms || 0) / 1000));
  if (totalSec < 60) return `${totalSec}s`;
  const h = Math.floor(totalSec / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  if (h > 0) return `${h}h${m}m${s}s`;
  return `${m}m${s}s`;
}

export function summarizePipeline(doc: PipelineDoc, statusLabel?: string): string {
  const id = String(doc.pipelineId || 'unknown');
  const name = String(doc.name || id);
  const tasks = Array.isArray(doc.tasks) ? doc.tasks : [];
  const topStatus = statusLabel ?? String(doc.status || 'unknown').toUpperCase();
  const lines: string[] = [
    `🎅 Pipeline ${name} [${id}]: ${topStatus} (${tasks.length} task(s))`,
  ];
  for (const t of tasks) {
    const taskId = String(t.id || '?');
    const tStatus = String(t.status || 'pending').toUpperCase();
    const model = t.model ? String(t.model) : '-';
    const dur = formatDuration(t.duration_ms);
    const logFile = t.log_file ? String(t.log_file) : taskLogPath(id, taskId);
    let line = `  ${taskId}  ${tStatus}  ${model}  ${dur}  log: ${logFile}`;
    if (String(t.status || '').toLowerCase() !== 'completed' && Array.isArray(t.live_log) && t.live_log.length > 0) {
      const lastNonEmpty = [...t.live_log].reverse().map(s => String(s ?? '').trim()).find(Boolean);
      if (lastNonEmpty) {
        const trimmed = redactWorkerSecrets(lastNonEmpty).replace(/\s+/g, ' ').slice(0, 160);
        line += ` — ${trimmed}`;
      }
    }
    if (t.summary_file) line += `  summary: ${t.summary_file}`;
    lines.push(line);
  }
  lines.push('Next: verify with `status` and the task logs before reporting.');
  return lines.join('\n');
}

function runnerLogTail(id: string): string {
  const file = runLogPath(id);
  let fd: number | undefined;
  try {
    fd = fs.openSync(file, 'r');
    const size = fs.fstatSync(fd).size;
    const buffer = Buffer.alloc(Math.min(size, 8192)); // bound I/O even for a huge runner log
    const n = fs.readSync(fd, buffer, 0, buffer.length, size - buffer.length);
    const tail = buffer.toString('utf8', 0, n).trimEnd().split('\n').slice(-20).join('\n').slice(-2000);
    return `\nRunner log tail (${file}):\n${tail || '(empty)'}`;
  } catch (err: any) { return `\nRunner log tail (${file}):\n(unavailable: ${err.code || 'read failed'})`; }
  finally { if (fd !== undefined) fs.closeSync(fd); }
}

export interface WaitOptions {
  timeoutSeconds?: number;
  intervalMs?: number;
  graceMs?: number;
  any?: boolean;
}

export interface WaitResult {
  code: 0 | 1 | 2 | 3 | 124;
  output?: string;
  error?: string;
  doc?: PipelineDoc;
  docs?: PipelineDoc[];
  parts?: WaitResult[];
}

export function parseWaitArgs(argv: string[]): { pipelineIds: string[]; opts: WaitOptions } | { error: string } {
  const pipelineIds: string[] = [];
  const opts: WaitOptions = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--timeout') {
      const val = argv[++i];
      const n = Number(val);
      if (!val || !Number.isFinite(n) || n <= 0) return { error: WAIT_USAGE };
      opts.timeoutSeconds = n;
    } else if (a === '--interval') {
      const val = argv[++i];
      const n = Number(val);
      if (!val || !Number.isFinite(n) || n <= 0) return { error: WAIT_USAGE };
      opts.intervalMs = n;
    } else if (a === '--any') {
      opts.any = true;
    } else if (a.startsWith('-') || !a || sanitizeId(a) !== a) {
      return { error: WAIT_USAGE };
    } else {
      if (!pipelineIds.includes(a)) pipelineIds.push(a);
    }
  }
  if (!pipelineIds.length) return { error: WAIT_USAGE };
  return { pipelineIds, opts };
}

/** One nonblocking observation, shared by CLI wait and the runner's after gate. */
export class PipelineWatcher {
  public doc?: PipelineDoc;
  private mtimeMs = -1;
  private size = -1;
  private stat?: fs.Stats;
  constructor(public readonly id: string, private grace = goneGraceMs()) {}

  public check(): WaitResult | undefined {
    const file = pipelineStatePath(this.id);
    let stat: fs.Stats;
    try { stat = this.stat = fs.statSync(file); }
    catch {
      if (!this.doc) return { code: 2, error: `🎅 wait: no pipeline state file for "${this.id}" (${file})` };
      stat = this.stat!; // retain the last observation and its gone grace, as single-id wait always did
    }
    if (!this.doc || stat.mtimeMs !== this.mtimeMs || stat.size !== this.size) {
      try {
        const parsed = JSON.parse(fs.readFileSync(file, 'utf8')) as PipelineDoc;
        if (parsed && typeof parsed === 'object') {
          this.doc = parsed; this.mtimeMs = stat.mtimeMs; this.size = stat.size;
        }
      } catch { /* tolerate partial JSON; retry next tick, retaining the previous observation */ }
    }
    if (!this.doc) return undefined;
    const doc = this.doc, status = String(doc.status || 'unknown').toLowerCase();
    if (TERMINAL_STATUSES.has(status)) {
      const allCompleted = status === 'completed' && (Array.isArray(doc.tasks) ? doc.tasks : [])
        .every(t => String(t.status || '').toLowerCase() === 'completed');
      return { code: allCompleted ? 0 : 1, output: summarizePipeline(doc), doc };
    }
    if (ACTIVE_STATUSES.has(status) && pidDead(doc.runner_pid) && Date.now() - stat.mtimeMs >= this.grace) {
      return { code: 3, output: summarizePipeline(doc, 'RUNNER GONE') + runnerLogTail(this.id), doc };
    }
    return undefined;
  }

  public timeout(seconds: number): WaitResult {
    const doc = this.doc || { pipelineId: this.id, name: this.id, status: 'unknown', tasks: [] };
    return { code: 124, output: summarizePipeline(doc,
      `STILL ${String(doc.status || 'unknown').toUpperCase()} (timed out after ${seconds}s)`), doc };
  }
}

export async function waitForPipeline(id: string, opts: WaitOptions = {}): Promise<WaitResult> {
  return waitForPipelines([id], opts);
}

export async function waitForPipelines(ids: string[], opts: WaitOptions = {}): Promise<WaitResult> {
  if (!ids.length || ids.some(id => !id || typeof id !== 'string' || sanitizeId(id) !== id)) {
    return { code: 2, error: WAIT_USAGE };
  }
  const watchers = [...new Set(ids)].map(id => new PipelineWatcher(id, opts.graceMs));
  // Validate every id before --any can return a terminal sibling.
  for (const watcher of watchers) {
    const result = watcher.check();
    if (result?.code === 2) return result;
  }
  const timeoutS = opts.timeoutSeconds ?? DEFAULT_WAIT_TIMEOUT_S;
  const deadline = Date.now() + timeoutS * 1000;
  const results = new Map<PipelineWatcher, WaitResult>();
  while (true) {
    for (const watcher of watchers) {
      if (results.has(watcher)) continue;
      const result = watcher.check();
      if (result) results.set(watcher, result);
    }
    const first = [...results.entries()][0];
    if ((opts.any && first) || results.size === watchers.length || Date.now() >= deadline) {
      if (opts.any && first) {
        const [watcher, result] = first;
        return watchers.length === 1 ? result : { ...result,
          output: `🎅 First finished: ${watcher.id}\n${result.output || ''}` };
      }
      const all = watchers.map(w => results.get(w) || w.timeout(timeoutS));
      if (all.length === 1) return all[0];
      return { code: all.some(r => r.code === 124) ? 124 : (all.find(r => r.code !== 0)?.code ?? 0),
        output: all.map(r => r.output).filter(Boolean).join('\n\n'),
        error: all.map(r => r.error).filter(Boolean).join('\n') || undefined,
        parts: all, docs: all.filter(r => [0, 1, 3].includes(r.code) && r.doc).map(r => r.doc!) };
    }
    await new Promise(r => setTimeout(r, Math.max(10, Math.min(opts.intervalMs ?? DEFAULT_WAIT_INTERVAL_MS, deadline - Date.now()))));
  }
}

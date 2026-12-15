import { childEnv, redactField } from './workerSecrets';
import * as fs from 'fs';
import { createHash, randomUUID } from 'crypto';
import { claimDirectory } from './atomicDirectoryLock';
import * as path from 'path';
import { execFileSync } from 'child_process';
import { SwarmPipeline, WorkerTask } from '../types';
import { MAX_LIVE_LOG_LINE_CHARS, redactWorkerSecrets, short } from './workerOutput';
import { santaworkHome } from './configBootstrap';

/**
 * On-disk state of /santa run pipelines, polled by the dashboard.
 *
 * Each pipeline owns ~/.santawork/pipelines/<pipelineId>.json, so swarms running at the same time (from
 * different projects or sessions) never overwrite each other. ~/.santawork/active_pipeline.json is still
 * written as a copy of the most recently updated pipeline for older readers; nothing should treat it as the
 * only pipeline.
 */
export const DEFAULT_PIPELINE_RETENTION_DAYS = 30;
export const DEFAULT_RUNS_RETENTION_DAYS = 30;
export const PIPELINE_TTL_MS = DEFAULT_PIPELINE_RETENTION_DAYS * 24 * 3600 * 1000; // finished pipeline files older than this are pruned
export const PERSIST_THROTTLE_MS = 200;           // workers stream many chunks: write at most this often

const stateDir = () => santaworkHome();
export const pipelinesDir = () => path.join(stateDir(), 'pipelines');
export const pipelineStatePath = (pipelineId: string) => path.join(pipelinesDir(), `${pipelineId}.json`);
export const legacyStatePath = () => path.join(stateDir(), 'active_pipeline.json');
/** stdout/stderr of a background swarm runner: ~/.santawork/runs/<pipelineId>.log */
export const runsDir = () => path.join(stateDir(), 'runs');
export const runLogPath = (pipelineId: string) => path.join(runsDir(), `${pipelineId}.log`);
/** Path segments take the worktree-name character class, so a weird id can never escape runs/. */
export const sanitizeId = (id: string) => id.replace(/[^a-zA-Z0-9._-]/g, '_');
/** Full output of one task, appended live: ~/.santawork/runs/<pipelineId>/<taskId>.log */
export const taskLogPath = (pipelineId: string, taskId: string) =>
  path.join(runsDir(), sanitizeId(pipelineId), `${sanitizeId(taskId)}.log`);
export const taskSummaryPath = (pipelineId: string, taskId: string) => taskLogPath(pipelineId, taskId).replace(/\.log$/, '.summary.json');

function writeAtomic(file: string, body: string): void {
  const tmp = `${file}.${randomUUID()}.tmp`;
  try {
    fs.writeFileSync(tmp, body, { flag: 'wx', mode: 0o600 });
    fs.renameSync(tmp, file);
  } finally { fs.rmSync(tmp, { force: true }); }
}

function pidAlive(pid: unknown): boolean {
  if (typeof pid !== 'number' || pid <= 0) return true; // unknown runner: assume alive, never prune on a guess
  try { process.kill(pid, 0); return true; }
  catch (e: any) { return e?.code === 'EPERM'; }
}

/**
 * Delete pipeline files that finished (or whose runner is gone) and were last written more than ttlMs ago.
 * A runner killed with SIGKILL never gets to mark its pipeline failed, so a dead runner_pid counts as finished.
 */
export function prunePipelineFiles(now = Date.now(), ttlMs = PIPELINE_TTL_MS, keepId?: string, after: string[] = []): string[] {
  const dir = pipelinesDir();
  let names: string[];
  try { names = fs.readdirSync(dir); } catch { return []; } // no dir yet: nothing to prune
  const removed: string[] = [];
  for (const name of names) {
    if (name === `${keepId}.json` || after.some(id => name === `${id}.json`)) continue; // launch still needs these states
    const file = path.join(dir, name);
    try {
      if (now - fs.statSync(file).mtimeMs <= ttlMs) continue;
      if (name.endsWith('.json')) {
        let data: any = null;
        try { data = JSON.parse(fs.readFileSync(file, 'utf8')); } catch { /* unreadable and past retention: garbage */ }
        if (data && typeof data.runner_pid === 'number' && pidAlive(data.runner_pid)) continue;
        const finished = !data || FINISHED_STATUSES.includes(data.status) || !pidAlive(data.runner_pid);
        if (!finished) continue;
      } else if (!name.endsWith('.tmp')) continue; // only our .json files and leftover .tmp files
      fs.unlinkSync(file);
      removed.push(name);
      if (name.endsWith('.json')) {
        for (const ext of ['.reported', '.wake']) try { fs.unlinkSync(file.slice(0, -5) + ext); } catch {}
      }
    } catch { /* raced with another runner pruning/writing the same file: skip it */ }
  }
  return removed;
}

/** Best-effort startup maintenance: async I/O, a 2s/5000-entry budget, no symlink traversal.
 * Exclusive creation serializes cooperating pruners; unknown/corrupt pipeline ownership is retained. */
export async function pruneRunFiles(retentionDays = DEFAULT_RUNS_RETENTION_DAYS, keepIds: string[] = []): Promise<void> {
  const io = fs.promises, root = runsDir(), deadline = Date.now() + 2000;
  const cutoff = Date.now() - (Number.isFinite(retentionDays) && retentionDays >= 0 ? retentionDays : DEFAULT_RUNS_RETENTION_DAYS) * 86400000;
  let remaining = 5000, locked = false;
  const lock = path.join(root, '.prune-lock');
  const budget = () => { if (--remaining < 0 || Date.now() >= deadline) throw new Error('maintenance budget exhausted'); };
  const warn = (err: any) => console.warn(`⚠️ runs prune: ${err.code || err.message || 'failed'}`);
  const protectedIds = new Set(keepIds.map(sanitizeId));
  try {
    if ((await io.lstat(stateDir())).isSymbolicLink() || !(await io.lstat(root)).isDirectory()) return;
    const handle = await io.open(lock, 'wx', 0o600); locked = true; await handle.close();
    try {
      const states = await io.opendir(pipelinesDir());
      for await (const entry of states) {
        budget();
        if (!entry.name.endsWith('.json') || /\.(cancel|relay)\.json$/.test(entry.name)) continue;
        const id = entry.name.slice(0, -5);
        if (!entry.isFile()) { protectedIds.add(sanitizeId(id)); continue; }
        try {
          const doc = JSON.parse(await io.readFile(path.join(pipelinesDir(), entry.name), 'utf8'));
          if (pidAlive(doc.runner_pid)) protectedIds.add(sanitizeId(id));
          if (typeof doc.resumedFrom === 'string') protectedIds.add(sanitizeId(doc.resumedFrom));
        } catch (err: any) { protectedIds.add(sanitizeId(id)); warn(err); }
      }
    } catch (err: any) { if (err.code !== 'ENOENT') throw err; }
    const remove = async (file: string): Promise<void> => {
      budget();
      const stat = await io.lstat(file);
      if (!stat.isDirectory()) { await io.unlink(file); return; } // includes links: unlink, never traverse
      const dir = await io.opendir(file);
      for await (const entry of dir) await remove(path.join(file, entry.name));
      await io.rmdir(file);
    };
    const runs = await io.opendir(root);
    for await (const entry of runs) {
      budget();
      if (!entry.isDirectory() && !(entry.isFile() && entry.name.endsWith('.log'))) continue;
      const id = entry.isDirectory() ? entry.name : entry.name.slice(0, -4);
      if (protectedIds.has(id)) continue;
      try {
        const file = path.join(root, entry.name), stat = await io.lstat(file);
        if (!stat.isSymbolicLink() && stat.mtimeMs < cutoff) await remove(file);
      } catch (err: any) { if (err.code !== 'ENOENT') warn(err); }
    }
  } catch (err: any) { if (!['ENOENT', 'EEXIST'].includes(err.code)) warn(err); }
  finally {
    if (locked) try { await io.unlink(lock); } catch (err: any) { if (err.code !== 'ENOENT') warn(err); }
  }
}

interface PipelineMeta {
  cwd: string;
  sessionId: string | null;
  harness?: string | null;
  repositoryRoot?: string;
  launchOrigin?: 'spec' | 'inline';
}

/** Identity of the launch checkout, not a task worktree or a spelling of a subdirectory. */
export function canonicalRepositoryRoot(cwd: string): string {
  if (!cwd || typeof cwd !== 'string') throw new Error('missing repository cwd');
  return fs.realpathSync(execFileSync('git', ['rev-parse', '--show-toplevel'],
    { cwd, env: childEnv(), encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], timeout: 1500, maxBuffer: 16384 }).trim());
}

export function canReportPipeline(doc?: PipelineDoc): boolean {
  const { SANTA_SWARM, SANTA_ROLE, SANTA_CHAT_SID, SANTA_DASHBOARD_CHAT } = process.env;
  return SANTA_SWARM !== '1' && (!SANTA_ROLE || SANTA_ROLE === 'boss') &&
    (!doc?.chat_sid || (SANTA_DASHBOARD_CHAT === '1' && doc.chat_sid === SANTA_CHAT_SID));
}

export function pipelineSnapshot(p: SwarmPipeline, meta: PipelineMeta, terminalSeq = 0): object {
  const doc = {
    pipelineId: p.pipelineId, name: p.name, status: p.status, mode: p.mode,
    after: p.after, afterPolicy: p.afterPolicy,
    ...(p.resumedFrom ? { resumedFrom: p.resumedFrom } : {}),
    cwd: meta.cwd, repositoryRoot: meta.repositoryRoot, launchOrigin: meta.launchOrigin,
    launch_harness: meta.harness || p.launchHarness || null,
    session_id: meta.sessionId, runner_pid: process.pid, updated_at: Date.now(),
    chat_sid: canReportPipeline() && process.env.SANTA_DASHBOARD_CHAT === '1' ? process.env.SANTA_CHAT_SID || meta.sessionId : undefined,
    terminalSeq,
    tasks: p.tasks.map(t => ({
      id: t.id, title: t.title, role: t.type === 'script_only' ? 'script' : 'worker', status: t.status, type: t.type,
      model: t.modelBadge ? `${t.modelBadge.provider}/${t.modelBadge.model}` : null,
      cli: t.workerCli || (t.type === 'script_only' ? 'script' : null),
      effort: t.modelBadge?.effort || t.effort || null, backend: t.modelBadge?.backend || null,
      task_mode: t.mode || null, requested_mode: t.requestedMode ?? null,
      mode_reason: t.modeReason || null, pool_remap: t.poolRemap || null,
      pinned_card: t.pinnedCard || null, pinned_job: t.pinnedJob || null,
      jev_line: t.jevLine || null, jev_meta: t.jevMeta || null,
      attempts: t.attempts || [], started_at: t.startedAt || null,
      depends_on: t.dependsOn || [], scope: t.scope || [],
      duration_ms: t.durationMs || (t.startedAt ? Date.now() - t.startedAt : 0),
      live_log: t.liveLog.slice(-25).map(l => short(redactWorkerSecrets(String(l)), MAX_LIVE_LOG_LINE_CHARS)), worktree: t.worktreeDir || meta.cwd, pid: t.pid ?? null,
      cancellation: t.cancellation,
      ...(t.worktree === 'none' ? { worktree_mode: 'none' } : {}),
      log_file: taskLogPath(p.pipelineId, t.id), // the full output lives here; live_log is only the tail
      summary_file: t.summaryPath || taskSummaryPath(p.pipelineId, t.id),
      headSha: t.headSha, hasUncommittedChanges: t.hasUncommittedChanges,
      finalResult: t.finalResult === undefined ? undefined : redactWorkerSecrets(t.finalResult).slice(0, 4000),
    })),
  };
  return FINISHED_STATUSES.includes(doc.status) ? { ...doc, terminalGen: terminalGeneration(doc) } : doc;
}

export interface PipelinePersister {
  (p: SwarmPipeline, force?: boolean): void;
  /** last write error, if any (the dashboard is then stale); cleared by the next successful write */
  error: string | null;
}

/** One persisted pipeline state file (pipelineSnapshot's on-disk shape), as read back by /santa status. */
export interface PipelineDoc {
  launch_harness?: string | null;
  chat_sid?: string | null;
  terminalGen?: string;
  terminalSeq?: number;
  pipelineId?: string;
  after?: string[];
  afterPolicy?: 'completed' | 'finished';
  resumedFrom?: string;
  cwd?: string;
  repositoryRoot?: string;
  launchOrigin?: 'spec' | 'inline';
  name?: string;
  status?: string;
  mode?: string;
  runner_pid?: number | null;
  updated_at?: number;
  tasks?: Array<{
    id?: string; title?: string; status?: string; type?: string; model?: string | null;
    cli?: WorkerTask['workerCli'] | 'script' | null; effort?: string | null; backend?: string | null;
    task_mode?: WorkerTask['mode'] | null; requested_mode?: WorkerTask['requestedMode'];
    mode_reason?: string | null; pool_remap?: string | null; pinned_card?: string | null; pinned_job?: string | null;
    jev_line?: string | null; jev_meta?: WorkerTask['jevMeta'] | null; attempts?: WorkerTask['attempts'];
    started_at?: number | null; depends_on?: string[]; scope?: string[];
    headSha?: string; hasUncommittedChanges?: boolean; finalResult?: string;
    duration_ms?: number; live_log?: string[]; worktree?: string; worktree_mode?: 'none'; log_file?: string; summary_file?: string;
  }>;
}

/** Resume uses outcomes only: prompts always come from the supplied spec, never persisted state. */
export function readResumeState(id: string, taskIds: string[], launchCwd: string): PipelineDoc {
  if (!/^[a-zA-Z0-9_-][a-zA-Z0-9._-]*$/.test(id)) throw new Error('invalid previous pipeline id');
  let previous: PipelineDoc;
  try { previous = JSON.parse(fs.readFileSync(pipelineStatePath(id), 'utf8')); }
  catch (err: any) { throw new Error(`cannot resume ${id}: previous state missing or unreadable (${err.code || 'invalid JSON'})`); }
  if (!previous || !Array.isArray(previous.tasks)) throw new Error(`cannot resume ${id}: invalid previous state`);
  if (previous.launchOrigin === 'inline') throw new Error(`cannot resume ${id}: inline-origin pipelines cannot be resumed; supply a new spec`);
  let sourceRoot: string;
  try { sourceRoot = previous.repositoryRoot ?? canonicalRepositoryRoot(previous.cwd!); }
  catch { throw new Error(`cannot resume ${id}: cannot resolve source repository from persisted cwd ${JSON.stringify(previous.cwd)}; resume must be started from the source repository`); }
  let currentRoot: string;
  try { currentRoot = canonicalRepositoryRoot(launchCwd); }
  catch { throw new Error(`cannot resume ${id}: cannot resolve current repository ${launchCwd}; source repository is ${sourceRoot}`); }
  if (sourceRoot !== currentRoot) {
    throw new Error(`cannot resume ${id}: source repository ${sourceRoot} differs from current repository ${currentRoot}; resume must be started from the source repository`);
  }
  const pid = previous.runner_pid;
  if (!Number.isSafeInteger(pid) || pid! <= 0) throw new Error(`cannot resume ${id}: unknown previous runner pid`);
  try { process.kill(pid!, 0); }
  catch (err: any) {
    if (err.code !== 'ESRCH') throw new Error(`cannot resume ${id}: previous runner ${pid} is still alive or inaccessible`);
    const oldIds = previous.tasks.map(t => t.id);
    if (oldIds.length !== taskIds.length || new Set(oldIds).size !== oldIds.length ||
        taskIds.some(taskId => !oldIds.includes(taskId))) {
      throw new Error(`cannot resume ${id}: spec task ids must match the previous pipeline task ids exactly`);
    }
    return previous;
  }
  throw new Error(`cannot resume ${id}: previous runner ${pid} is still alive`);
}

/** Every pipeline state file on disk, newest (updated_at) first. Unreadable files are skipped. */
export function readPipelineSnapshots(strict = false): PipelineDoc[] {
  let names: string[];
  try { names = fs.readdirSync(pipelinesDir()); }
  catch (err: any) { if (strict && err.code !== 'ENOENT') throw err; return []; }
  const docs: PipelineDoc[] = [];
  for (const name of names) {
    if (!name.endsWith('.json') || name.endsWith('.cancel.json') || name.endsWith('.relay.json')) continue;
    try {
      const doc = JSON.parse(fs.readFileSync(path.join(pipelinesDir(), name), 'utf8')) as PipelineDoc;
      if (doc && typeof doc === 'object') docs.push(doc);
    } catch (err) { if (strict) throw err; /* half-written or corrupt: skip it */ }
  }
  return docs.sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));
}

const ACTIVE_STATUSES = ['running', 'idle', 'queued'];
const FINISHED_STATUSES = ['completed', 'failed', 'cancelled'];
export const pipelineFinished = (d: PipelineDoc) => FINISHED_STATUSES.includes(d.status || '')
  || (ACTIVE_STATUSES.includes(d.status || '') && !pidAlive(d.runner_pid));

function terminalGeneration(doc: { status?: string; terminalSeq?: number; tasks?: Pick<NonNullable<PipelineDoc['tasks']>[number],
  'id' | 'status' | 'attempts' | 'headSha' | 'finalResult'>[] }): string {
  const status = FINISHED_STATUSES.includes(doc.status || '') ? doc.status : 'failed (runner gone)';
  const outcomes = (doc.tasks || []).map(t => [t.id, t.status, t.attempts?.length || 0, t.headSha, t.finalResult]);
  return createHash('sha256').update(JSON.stringify(doc.terminalSeq ? [status, outcomes, doc.terminalSeq] : [status, outcomes])).digest('hex');
}

function sidecar(id: string, suffix: string) {
  try { return JSON.parse(fs.readFileSync(path.join(pipelinesDir(), id + suffix), 'utf8')); }
  catch (err: any) { if (err.code !== 'ENOENT') throw err; }
}

function matches(doc: PipelineDoc, marker: any): boolean {
  return !!marker && marker.owner_sid === (doc.chat_sid || '') && marker.terminalGen === terminalGeneration(doc);
}

function notificationUnavailable(doc: PipelineDoc): boolean {
  const marker = sidecar(doc.pipelineId!, '.reported');
  if (marker?.reported_at && matches(doc, marker)) return true;
  const wake = sidecar(doc.pipelineId!, '.wake');
  if (!matches(doc, wake) || !Number.isSafeInteger(wake.pid) || wake.pid <= 0 || !pidAlive(wake.pid)) return false;
  if (wake.publisher === 'cli') return true;
  const now = Date.now();
  return Number.isSafeInteger(wake.ready_at) && Number.isSafeInteger(wake.expires_at) &&
    wake.ready_at <= now && now < wake.expires_at;
}

function underReportLock<T>(doc: PipelineDoc, fn: (base: string) => T): T | undefined {
  const id = doc.pipelineId;
  if (!id || sanitizeId(id) !== id || !canReportPipeline(doc)) return;
  const base = path.join(pipelinesDir(), id);
  try {
    const identity = { pid: process.pid, token: randomUUID() };
    for (let attempt = 0; attempt < 100; attempt++) {
      const lock = claimDirectory(base + '.lock', identity, o =>
        /^[a-f0-9-]+$/.test(o.token) ? { pid: o.pid, tombstone: o.token } : undefined);
      if ('release' in lock) {
        try {
          const current = sidecar(id, '.json');
          if (current?.pipelineId === id && pipelineFinished(current) && current.chat_sid === doc.chat_sid &&
              terminalGeneration(current) === terminalGeneration(doc)) return fn(base);
          return;
        } finally { lock.release(); }
      }
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 5);
    }
  } catch (err: any) { console.warn(`pipeline report warning: ${id}: ${err.code || 'invalid state'}`); }
}

export type ReportSettlement = (delivered: boolean) => void;

export function reservePipelineReport(doc: PipelineDoc): ReportSettlement | undefined {
  return underReportLock(doc, base => {
    if (notificationUnavailable(doc)) return;
    const claim = { publisher: 'cli', owner_sid: doc.chat_sid || '', terminalGen: terminalGeneration(doc), pid: process.pid, token: randomUUID() };
    const file = base + '.wake';
    writeAtomic(file, JSON.stringify(claim));
    return (delivered: boolean) => {
      underReportLock(doc, () => {
        if (sidecar(doc.pipelineId!, '.wake')?.token !== claim.token) return;
        if (delivered) writeAtomic(base + '.reported', JSON.stringify({
          owner_sid: claim.owner_sid, terminalGen: claim.terminalGen, reported_at: Date.now(),
        }));
        fs.unlinkSync(file);
      });
    };
  });
}

export function acknowledgeLegacyStatus(doc: PipelineDoc): void {
  if (!doc.chat_sid && pipelineFinished(doc)) reservePipelineReport(doc)?.(true);
}

/** Resolve a checkout from directories only, including .git files in linked worktrees; no git process. */
function sessionRepositoryRoot(cwd: string): string {
  const original = fs.realpathSync(cwd);
  for (let dir = original; ; dir = path.dirname(dir)) {
    if (fs.existsSync(path.join(dir, '.git'))) return dir;
    if (path.dirname(dir) === dir) return original;
  }
}

/** Bounded context only; showing a reminder is not acknowledging the result. */
export function sessionPipelineReport(cwd: string, settlements?: ReportSettlement[]): string {
  if (!canReportPipeline()) return '';
  try {
    const root = sessionRepositoryRoot(cwd);
    const docs = readPipelineSnapshots(true).filter(d => (d.repositoryRoot || d.cwd) === root);
    const running: PipelineDoc[] = [], finished: PipelineDoc[] = [];
    for (const d of docs) {
      if (!d.pipelineId || sanitizeId(d.pipelineId) !== d.pipelineId) continue;
      if (pipelineFinished(d)) {
        if (canReportPipeline(d) && !notificationUnavailable(d)) finished.push(d);
      } else if (ACTIVE_STATUSES.includes(d.status || '')) running.push(d);
    }
    // One ten-line budget: header + eight rows + footer (the overflow hint replaces the footer).
    // Partition the newest-first snapshots before slicing so active work always takes priority.
    const eligible = [...running, ...finished];
    const shown = eligible.slice(0, 8);
    const lines: string[] = [];
    const text = (s: unknown, n = 100) => String(s ?? '').replace(/[\x00-\x20\x7f]+/g, ' ').slice(0, n);
    for (const d of shown) {
      const terminal = finished.includes(d);
      if (terminal && d.chat_sid && settlements) {
        const settle = reservePipelineReport(d);
        if (!settle) continue;
        settlements.push(settle);
      }
      const counts: Record<string, number> = {};
      for (const t of d.tasks || []) { const s = text(t.status || 'pending', 24); counts[s] = (counts[s] || 0) + 1; }
      const status = terminal && !FINISHED_STATUSES.includes(d.status || '') ? 'runner_gone' : d.status;
      lines.push(`${text(d.name || d.pipelineId)} [${text(d.pipelineId)}], ${text(status)}, finished-at: ${terminal ? new Date(d.updated_at || 0).toLocaleString() : '-'}${status === 'runner_gone' ? ' (last update)' : ''}, ${Object.entries(counts).map(([s, n]) => `${s}=${n}`).join(' ')}, wait ${d.pipelineId}`);
    }
    const omitted = eligible.length - shown.length;
    const footer = omitted ? `--- ${omitted} pipelines omitted; run status --all` : '---';
    return lines.length ? `--- [SantaClaude Pipeline follow-up] ---\n${lines.join('\n')}\n${footer}` : '';
  } catch (err: any) {
    settlements?.splice(0).forEach(settle => settle(false));
    console.warn(`🎅 pipeline report warning: context unavailable (${err.code || 'invalid state'})`);
    return '';
  }
}
/** Finished pipelines stay visible in /santa status this long (they are pruned from disk much later). */
const FINISHED_VISIBLE_MS = 2 * 3600 * 1000;

/**
 * Pipelines /santa status shows, newest first: every launch-state pipeline (running/idle/queued — a dead
 * runner_pid is kept and flagged runner_gone so a crashed swarm is visible, not silently dropped) plus
 * finished ones from the last FINISHED_VISIBLE_MS.
 */
export function visiblePipelines(now = Date.now(), all = false): Array<PipelineDoc & { runner_gone: boolean }> {
  return readPipelineSnapshots()
    .map(d => ({ ...d, runner_gone: ACTIVE_STATUSES.includes(d.status || '') && !pidAlive(d.runner_pid) }))
    .filter(d => ACTIVE_STATUSES.includes(d.status || '')
      || (FINISHED_STATUSES.includes(d.status || '') && (all || now - (d.updated_at || 0) <= FINISHED_VISIBLE_MS)));
}

/**
 * persist(p) writes p's own state file (atomic tmp+rename, throttled to one write per PERSIST_THROTTLE_MS;
 * force=true writes now) and mirrors it to the legacy active_pipeline.json. The first write also prunes
 * old finished pipeline files.
 */
export function createPipelinePersister(meta: PipelineMeta,
                                        throttleMs = PERSIST_THROTTLE_MS, ttlMs = PIPELINE_TTL_MS): PipelinePersister {
  let lastWrite = 0;
  let pending: NodeJS.Timeout | null = null;
  let pruned = false;
  let previous: PipelineDoc | undefined;
  const persist = ((p: SwarmPipeline, force = false) => {
    const wait = throttleMs - (Date.now() - lastWrite);
    if (!force && wait > 0 && previous?.pipelineId === p.pipelineId && previous.status === p.status) {
      if (!pending) { pending = setTimeout(() => { pending = null; persist(p, true); }, wait); pending.unref(); }
      return;
    }
    if (pending) { clearTimeout(pending); pending = null; }
    lastWrite = Date.now();
    try {
      fs.mkdirSync(pipelinesDir(), { recursive: true });
      if (!pruned) { pruned = true; prunePipelineFiles(Date.now(), ttlMs, p.resumedFrom, p.after); }
      const terminal = FINISHED_STATUSES.includes(p.status);
      if (previous?.pipelineId !== p.pipelineId || previous.status !== p.status || terminal) {
        previous = sidecar(p.pipelineId, '.json');
      }
      const terminalSeq = (previous?.terminalSeq ?? 0) + Number(terminal && previous?.status !== p.status);
      if (!Number.isSafeInteger(terminalSeq) || terminalSeq < 0) throw new Error('invalid terminal sequence');
      const body = JSON.stringify(pipelineSnapshot(p, meta, terminalSeq), redactField);
      writeAtomic(pipelineStatePath(p.pipelineId), body);
      previous = { pipelineId: p.pipelineId, status: p.status, terminalSeq };
      writeAtomic(legacyStatePath(), body); // compat: = the most recently updated pipeline
      persist.error = null;
    } catch (e: any) {
      if (!persist.error) console.warn(`🎅 SantaClaude: cannot write pipeline state for ${p.pipelineId}: ${e.message}`);
      persist.error = e.message;
    }
  }) as PipelinePersister;
  persist.error = null;
  return persist;
}

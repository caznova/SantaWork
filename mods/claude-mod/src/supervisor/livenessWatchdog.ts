import { childEnv } from './workerSecrets';
import { execSync } from 'child_process';

export interface LivenessStatus {
  alive: boolean;
  stalled: boolean;
  totalCpuTime: number;
  cpuDelta: number;
  idleDurationMs: number;
  reason?: string;
}

/**
 * Share of one core the worker's process tree must burn between two checks to count as working.
 * An idle `claude` (waiting on the API, or hung) still ticks at ~1-4% (measured on its tree over 2s and 20s windows),
 * so "CPU moved at all" would keep a hung worker alive forever; real tool work (tsc, tests, builds) sits far above.
 */
const CPU_ACTIVE_SHARE = 0.10;

/** A swarm worker idle (no output, no subprocess change, no CPU) for 20 minutes is killed. */
export const DEFAULT_IDLE_TIMEOUT_SECONDS = 20 * 60;

/**
 * Stall = nothing happened for `timeoutSeconds` since the LAST activity, where activity is any of:
 *  - output on stdout/stderr (recordOutput)
 *  - the tree burning >= CPU_ACTIVE_SHARE of a core since the previous check (checked every time, not only at the deadline)
 *  - a process joining or leaving the tree (tool call spawned / finished) — its total CPU may go DOWN then,
 *    because the exited child's time leaves the sum, so CPU is diffed per pid instead of as one total
 */
export class ProcessLivenessWatchdog {
  private pid: number;
  private timeoutMs: number;
  private lastActivityTime: number;
  private lastSample: Map<number, number>;
  private lastSampleTime: number;

  constructor(pid: number, timeoutSeconds: number = DEFAULT_IDLE_TIMEOUT_SECONDS) {
    this.pid = pid;
    this.timeoutMs = Math.max(1, timeoutSeconds) * 1000;
    this.lastActivityTime = Date.now();
    this.lastSampleTime = Date.now();
    this.lastSample = this.sampleTree(pid) || new Map();
  }

  public recordOutput(): void {
    this.lastActivityTime = Date.now();
  }

  /** CPU seconds per pid for `pid` and all its descendants; null when `ps` fails (unknown, never evidence of a hang). */
  public sampleTree(pid: number): Map<number, number> | null {
    let out: string;
    try {
      out = execSync('ps -A -o pid=,ppid=,cputime=', {
        env: childEnv(), encoding: 'utf-8',
        timeout: 1000,
        stdio: ['ignore', 'pipe', 'ignore'],
      });
    } catch {
      return null;
    }
    const childrenMap = new Map<number, number[]>();
    const cpuMap = new Map<number, number>();
    for (const line of out.split('\n')) {
      const parts = line.trim().split(/\s+/);
      if (parts.length < 3) continue;
      const p = parseInt(parts[0], 10);
      const pp = parseInt(parts[1], 10);
      if (isNaN(p) || isNaN(pp)) continue;
      if (!childrenMap.has(pp)) childrenMap.set(pp, []);
      childrenMap.get(pp)!.push(p);
      // [[hh:]mm:]ss.ss
      cpuMap.set(p, parts[2].split(':').reduce((acc, x) => acc * 60 + parseFloat(x), 0));
    }

    const tree = new Map<number, number>();
    const toVisit = [pid];
    while (toVisit.length > 0) {
      const curr = toVisit.pop()!;
      if (tree.has(curr) || !cpuMap.has(curr)) continue;
      tree.set(curr, cpuMap.get(curr)!);
      toVisit.push(...(childrenMap.get(curr) || []));
    }
    return tree;
  }

  public sampleTreeCpuTime(pid: number): number {
    const tree = this.sampleTree(pid);
    if (!tree) return NaN;
    let total = 0;
    for (const t of tree.values()) total += t;
    return total;
  }

  public checkLiveness(): LivenessStatus {
    const now = Date.now();
    const tree = this.sampleTree(this.pid);
    if (!tree) {
      return { alive: true, stalled: false, totalCpuTime: 0, cpuDelta: 0,
               idleDurationMs: now - this.lastActivityTime, reason: 'CPU sample unavailable' };
    }

    // CPU burned since the last check by every pid in the tree now; a new pid's whole time is new work
    let cpuDelta = 0;
    let totalCpuTime = 0;
    let treeChanged = tree.size !== this.lastSample.size;
    for (const [p, t] of tree) {
      totalCpuTime += t;
      const before = this.lastSample.get(p);
      if (before === undefined) treeChanged = true;
      cpuDelta += Math.max(0, t - (before ?? 0));
    }
    const elapsedSec = Math.max(0.001, (now - this.lastSampleTime) / 1000);
    this.lastSample = tree;
    this.lastSampleTime = now;

    const cpuShare = cpuDelta / elapsedSec;
    let reason: string;
    if (treeChanged) {
      this.lastActivityTime = now;
      reason = 'process tree changed (subprocess started/finished)';
    } else if (cpuShare >= CPU_ACTIVE_SHARE) {
      this.lastActivityTime = now;
      reason = `CPU active (${(cpuShare * 100).toFixed(0)}% of a core)`;
    } else {
      reason = `quiet for ${((now - this.lastActivityTime) / 1000).toFixed(0)}s`;
    }

    const idleMs = now - this.lastActivityTime;
    if (idleMs < this.timeoutMs) {
      return { alive: true, stalled: false, totalCpuTime, cpuDelta, idleDurationMs: idleMs, reason };
    }
    return {
      alive: true,
      stalled: true,
      totalCpuTime,
      cpuDelta,
      idleDurationMs: idleMs,
      reason: `Hung: no output, no subprocess change and CPU < ${CPU_ACTIVE_SHARE * 100}% of a core for ${(idleMs / 1000).toFixed(1)}s`,
    };
  }
}

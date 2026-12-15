import { childEnv } from './workerSecrets';
import { execFile, execFileSync } from 'child_process';

export interface ProcessIdentity { pid: number; ppid: number; pgid: number; lstart: string }
export interface ProcessTreeSnapshot { processes: ProcessIdentity[]; runnerPgid: number }
export interface SignalledTree { pgids: number[]; pids: number[]; psFallback?: boolean }

function processTable(): ProcessIdentity[] | null {
  try {
    return execFileSync('ps', ['-A', '-o', 'pid=,ppid=,pgid=,lstart='],
      { env: childEnv(), encoding: 'utf8', timeout: 5000 }).split('\n').flatMap(line => {
      const match = /^\s*(\d+)\s+(\d+)\s+(\d+)\s+(.+?)\s*$/.exec(line);
      return match ? [{ pid: Number(match[1]), ppid: Number(match[2]), pgid: Number(match[3]), lstart: match[4] }] : [];
    });
  } catch { return null; }
}

/** One ps scan captures the root and all descendants, including tool children in separate process groups. */
export function snapshotProcessTree(rootPid: number, previous?: ProcessTreeSnapshot): ProcessTreeSnapshot {
  const table = processTable() || [];
  const runnerPgid = table.find(p => p.pid === process.pid)?.pgid || previous?.runnerPgid || 0;
  const byPid = new Map(table.map(p => [p.pid, p]));
  const priorRoot = previous?.processes.find(p => p.pid === rootPid);
  if (priorRoot && byPid.get(rootPid)?.lstart !== priorRoot.lstart) byPid.delete(rootPid);
  const knownGroups = new Map(previous?.processes.filter(p => p.pid === p.pgid).map(p => [p.pgid, p.lstart]) || []);
  const found = new Set<number>(byPid.has(rootPid) ? [rootPid] : []);
  const processes: ProcessIdentity[] = [];
  let added = true;
  while (added) {
    added = false;
    for (const p of table) {
      if (found.has(p.pid)) continue;
      const oldLeaderStart = knownGroups.get(p.pgid);
      const currentLeader = byPid.get(p.pgid);
      const sameGroup = oldLeaderStart && p.pgid !== runnerPgid
        && (!currentLeader || currentLeader.lstart === oldLeaderStart);
      if (!found.has(p.ppid) && !sameGroup) continue;
      found.add(p.pid);
      processes.push(p);
      added = true;
    }
  }
  const root = byPid.get(rootPid);
  if (root) processes.unshift(root);
  return { processes, runnerPgid };
}

/** Keep identities discovered before a parent exits; detached tool groups cannot be rediscovered afterward. */
export function mergeProcessTrees(previous: ProcessTreeSnapshot, latest: ProcessTreeSnapshot): ProcessTreeSnapshot {
  const processes = new Map(previous.processes.map(p => [`${p.pid}:${p.lstart}`, p]));
  for (const p of latest.processes) processes.set(`${p.pid}:${p.lstart}`, p);
  return { processes: [...processes.values()], runnerPgid: latest.runnerPgid || previous.runnerPgid };
}

/** Verify pid + lstart again before escalation so a recycled pid or group leader is never signalled. */
export function killProcessTree(rootPid: number, signal: NodeJS.Signals,
                                snapshot: ProcessTreeSnapshot = snapshotProcessTree(rootPid)): SignalledTree {
  const table = processTable();
  if (!table) {
    // The root is our spawned child and leads its own group, as the original group kill assumed.
    if (rootPid <= 1 || rootPid === process.pid || rootPid === snapshot.runnerPgid) return { pgids: [], pids: [] };
    try { process.kill(-rootPid, signal); return { pgids: [rootPid], pids: [], psFallback: true }; }
    catch { return { pgids: [], pids: [] }; }
  }
  const current = new Map(table.map(p => [p.pid, p]));
  const runnerPgid = current.get(process.pid)?.pgid || snapshot.runnerPgid;
  if (!runnerPgid) return { pgids: [], pids: [] };
  const alive = snapshot.processes.filter(p => p.pid > 1 && p.pid !== process.pid
    && current.get(p.pid)?.lstart === p.lstart && current.get(p.pid)?.pgid === p.pgid);
  const pgids: number[] = [];
  const pids: number[] = [];
  const leaders = new Set(alive.filter(p => p.pid === p.pgid && p.pgid > 1 && p.pgid !== runnerPgid).map(p => p.pgid));
  for (const pgid of new Set(snapshot.processes.map(p => p.pgid))) {
    if (pgid <= 1 || pgid === runnerPgid || leaders.has(pgid)) continue;
    const leader = snapshot.processes.find(p => p.pid === pgid && p.pgid === pgid);
    if (leader && !current.has(pgid) && alive.some(p => p.pgid === pgid)) leaders.add(pgid);
  }
  for (const pgid of leaders) {
    try { process.kill(-pgid, signal); pgids.push(pgid); } catch { /* already exited */ }
  }
  for (const p of alive) {
    if (leaders.has(p.pgid)) continue;
    try { process.kill(p.pid, signal); pids.push(p.pid); } catch { /* already exited */ }
  }
  return { pgids, pids };
}

/** Fail closed on an unavailable process table; use async ps so draining cannot delay sibling deadlines. */
export async function processTreeGone(rootPid: number, snapshot: ProcessTreeSnapshot): Promise<boolean> {
  const absent = (pid: number) => {
    try { process.kill(pid, 0); return false; }
    catch (err: any) { return err.code === 'ESRCH'; }
  };
  if (!absent(-rootPid)) return false;
  if (!snapshot.processes.length) return true;
  return new Promise(resolve => execFile('ps', ['-A', '-o', 'pid=,ppid=,pgid=,lstart='],
    { env: childEnv(), encoding: 'utf8', timeout: 5000 }, (err, stdout) => {
      if (err) { resolve(false); return; }
      const table = stdout.split('\n').flatMap(line => {
        const m = /^\s*(\d+)\s+(\d+)\s+(\d+)\s+(.+?)\s*$/.exec(line);
        return m ? [{ pid: Number(m[1]), pgid: Number(m[3]), lstart: m[4] }] : [];
      });
      const known = snapshot.processes;
      resolve(!table.some(p => known.some(old => old.pid === p.pid && old.lstart === p.lstart)
        || known.some(old => old.pid === old.pgid && old.pgid === p.pgid
          && !table.some(leader => leader.pid === old.pid && leader.lstart !== old.lstart))));
    }));
}

export function signalledTreeText(signalled: SignalledTree): string {
  return [...signalled.pgids.map(p => `pgid ${p}${signalled.psFallback ? ' (ps unavailable: group fallback)' : ''}`),
    ...signalled.pids.map(p => `pid ${p}`)].join(', ') || 'none';
}

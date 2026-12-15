import * as fs from 'fs';
import * as path from 'path';
import { createHash, randomUUID } from 'crypto';
import { claimDirectory } from './atomicDirectoryLock';
import { liveChildCount } from './childRegistry';
import { santaworkHome } from './configBootstrap';

export const EXCLUSIVE_KEY = /^[A-Za-z0-9_.-]{1,64}$/;
interface Owner { runnerPid: number; pipelineId: string; taskId: string; acquiredAt: string; token?: string }
type Claim = { release: () => void } | { waiting: string };
const releases = new Set<() => void>();
let hooked = false;

/** One nonblocking attempt; the scheduler retries without reserving a preparation/running slot. */
export function claimExclusive(home: string, key: string, pipelineId: string, taskId: string): Claim {
  if (!EXCLUSIVE_KEY.test(key)) throw new Error('invalid exclusive key');
  const lock = path.join(santaworkHome(process.env, home), 'locks', `exclusive-${key}`);
  fs.mkdirSync(path.dirname(lock), { recursive: true, mode: 0o700 });
  const owner: Owner = { runnerPid: process.pid, pipelineId, taskId, acquiredAt: new Date().toISOString(), token: randomUUID() };
  const claim = claimDirectory(lock, owner, (old, raw) => ({ pid: old.runnerPid,
    tombstone: createHash('sha256').update(raw).digest('hex') }));
  if (!('release' in claim)) return { waiting: `⏳ waiting for exclusive "${key}" held by ${claim.owner?.pipelineId || 'unknown'}/${claim.owner?.taskId || 'unknown'}` };
  const release = () => {
    try { claim.release(); releases.delete(release); }
    catch (err: any) { console.warn(`⚠️ exclusive "${key}" release failed: ${err.code || err.message}`); }
  };
  releases.add(release);
  if (!hooked) {
    hooked = true;
    // Normal settlement and signal shutdown wait for tree death. A synchronous forced
    // exit cannot await: never voluntarily unlock while a tracked tree remains alive.
    process.on('exit', () => { if (!liveChildCount()) for (const release of releases) release(); });
  }
  return { release };
}

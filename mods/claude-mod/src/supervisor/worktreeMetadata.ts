import * as fs from 'fs';
import * as path from 'path';
import { randomUUID } from 'crypto';
import { preparationProcess } from './preparationProcess';
import { claimDirectory } from './atomicDirectoryLock';

const tails = new Map<string, Promise<void>>();
const delay = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms));

/** Cooperating runners serialize only Git's shared worktree metadata, not task preparation/work. */
export async function withWorktreeMetadata<T>(repo: string, operation: () => Promise<T>, waitMs = 30_000): Promise<T> {
  const common = fs.realpathSync((await preparationProcess('git',
    ['rev-parse', '--path-format=absolute', '--git-common-dir'], repo)).trim());
  const lock = path.join(common, 'santa-worktree.lock');
  const deadline = Date.now() + waitMs;
  const timeout = () => new Error(`Timed out waiting for worktree metadata lock ${lock} (${waitMs}ms); owner is live or cannot be verified`);
  // FIFO in this process, shared by all bridge instances and canonical worktree aliases.
  const previous = tails.get(common) || Promise.resolve();
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const tail = previous.then(() => gate);
  tails.set(common, tail);
  void tail.then(() => { if (tails.get(common) === tail) tails.delete(common); });
  let timer: NodeJS.Timeout | undefined;
  let unlock: (() => void) | undefined;
  try {
    await Promise.race([previous, new Promise<never>((_, reject) => {
      timer = setTimeout(() => reject(timeout()), waitMs);
    })]);
    clearTimeout(timer);
    while (!unlock) {
      if (Date.now() >= deadline) throw timeout();
      const claim = claimDirectory(lock, { pid: process.pid, token: randomUUID() }, owner =>
        /^[a-f0-9-]{36}$/.test(owner.token) ? { pid: owner.pid, tombstone: owner.token } : undefined);
      if ('release' in claim) unlock = claim.release;
      else await delay(50);
    }
    return await operation();
  } finally {
    clearTimeout(timer);
    try { unlock?.(); }
    finally { release(); }
  }
}

/** All worktree add/prune/remove/list callers must use this entry point. */
export function worktreeGit(repo: string, args: string[]): Promise<string> {
  return withWorktreeMetadata(repo, () => preparationProcess('git', args, repo));
}

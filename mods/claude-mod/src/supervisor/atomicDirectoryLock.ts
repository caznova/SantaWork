import * as fs from 'fs';
import * as path from 'path';

export const dead = (pid: unknown): boolean => {
  if (!Number.isSafeInteger(pid) || Number(pid) <= 0) return false;
  try { process.kill(Number(pid), 0); return false; }
  catch (err: any) { return err.code === 'ESRCH'; } // EPERM/unknown is not death proof.
};

/** Nonblocking atomic claim. Callers own retry/FIFO policy and the lifetime of the returned release. */
export function claimDirectory<T>(lock: string, owner: T,
  staleIdentity: (owner: T, raw: string) => { pid: unknown; tombstone: string } | undefined,
): { release: () => void } | { owner?: T } {
  if (!fs.existsSync(lock)) {
    const staging = fs.mkdtempSync(`${lock}.tmp-`);
    try {
      fs.writeFileSync(path.join(staging, 'owner.json'), JSON.stringify(owner), { flag: 'wx', mode: 0o600 });
      fs.renameSync(staging, lock);
      let released = false;
      return { release() {
        if (released) return;
        fs.renameSync(lock, staging);
        released = true;
        fs.rmSync(staging, { recursive: true, force: true });
      } };
    } catch (err: any) {
      fs.rmSync(staging, { recursive: true, force: true });
      if (!['ENOTEMPTY', 'EEXIST'].includes(err.code)) throw err;
    }
  }
  let previous: T | undefined;
  try {
    const raw = fs.readFileSync(path.join(lock, 'owner.json'), 'utf8');
    previous = JSON.parse(raw);
    const stale = previous && staleIdentity(previous, raw);
    // Permanent nonempty, deterministic tombstones prevent a paused stale reaper
    // from renaming a replacement live lock (unique reaper destinations have an ABA race).
    if (stale && dead(stale.pid)) fs.renameSync(lock, `${lock}.dead-${stale.tombstone}`);
  } catch (err: any) {
    if (!['ENOENT', 'ENOTEMPTY', 'EEXIST'].includes(err.code) && !(err instanceof SyntaxError)) throw err;
  }
  return { owner: previous }; // missing/malformed ownership fails closed, never reclaimed by age
}

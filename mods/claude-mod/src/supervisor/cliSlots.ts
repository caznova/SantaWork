import * as fs from 'fs';
import * as path from 'path';
import { WorkerCli } from './cliBackends';

/**
 * Machine-wide cap on how many workers of one CLI run at once (engine_policy.cli_concurrency, e.g.
 * {"agy": 2, "muse": 2}; a CLI without a limit is unlimited). Every `/santa run` is its own process, so the
 * count lives on disk: slot i of a CLI is held by `~/.santawork/slots/<cli>/<i>.lock` (created O_EXCL, holds the
 * owner pid). The owner touches its lock every HEARTBEAT_MS; a lock whose pid is gone, or whose heartbeat is older
 * than STALE_MS (its pid was reused by an unrelated process), is stale and reclaimed — under a per-CLI mkdir mutex
 * with a re-read, so two processes can never both reclaim the same slot.
 */
export type ReleaseSlot = () => void;

export const HEARTBEAT_MS = 15000;
export const STALE_MS = 60000;

const held = new Set<string>();
let exitHooked = false;

function pidAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try { process.kill(pid, 0); return true; } catch (e: any) { return e?.code === 'EPERM'; }
}

function ownerOf(file: string): number {
  try { return parseInt(fs.readFileSync(file, 'utf8'), 10); } catch { return NaN; }
}

export class CliSlots {
  constructor(private limits: () => Partial<Record<WorkerCli, number>>, private dir: string) {}

  public limitFor(cli: WorkerCli): number {
    const n = Number(this.limits()[cli]);
    return Number.isInteger(n) && n > 0 ? n : Infinity;
  }

  /** Slots of `cli` held right now by live processes (for log lines). */
  public busy(cli: WorkerCli): number {
    const d = path.join(this.dir, cli);
    let n = 0;
    try { for (const f of fs.readdirSync(d)) if (f.endsWith('.lock') && this.live(path.join(d, f))) n++; } catch {}
    return n;
  }

  /** Take a free slot without waiting; null when all are busy. Unlimited CLIs always succeed. */
  public tryAcquire(cli: WorkerCli): ReleaseSlot | null {
    const limit = this.limitFor(cli);
    if (limit === Infinity) return () => {};
    const d = path.join(this.dir, cli);
    fs.mkdirSync(d, { recursive: true });
    for (let i = 0; i < limit; i++) {
      const file = path.join(d, `${i}.lock`);
      if (this.create(file) || (this.reclaimIfStale(d, file) && this.create(file))) return this.releaser(file);
    }
    return null;
  }

  /** Wait (polling) until a slot of `cli` is free; `onWait` is called once if it has to wait at all. */
  public async acquire(cli: WorkerCli, onWait?: () => void, pollMs = 1000,
                       deadline = Infinity, signal?: AbortSignal): Promise<ReleaseSlot | null> {
    if (signal?.aborted) return null;
    let release = this.tryAcquire(cli);
    if (!release) onWait?.();
    while (!release && Date.now() < deadline) {
      await new Promise(r => setTimeout(r, Math.min(pollMs, Math.max(1, deadline - Date.now()))));
      if (signal?.aborted || Date.now() >= deadline) return null;
      release = this.tryAcquire(cli);
    }
    return release;
  }

  private create(file: string): boolean {
    try { fs.writeFileSync(file, String(process.pid), { flag: 'wx' }); return true; }
    catch (e: any) { if (e?.code === 'EEXIST') return false; throw e; }
  }

  private live(file: string): boolean {
    return pidAlive(ownerOf(file)) && this.ageMs(file) < STALE_MS;
  }

  private reclaimIfStale(d: string, file: string): boolean {
    if (this.live(file)) return false;
    const mutex = path.join(d, '.reclaim');
    try { fs.mkdirSync(mutex); }
    catch {
      // a holder that died inside this tiny section leaves the mutex behind: break it after 10s
      try { if (Date.now() - fs.statSync(mutex).mtimeMs > 10000) fs.rmdirSync(mutex); } catch {}
      return false;
    }
    try {
      // re-read under the mutex: someone may have reclaimed and re-created it since our first look
      if (this.live(file)) return false;
      if (Number.isNaN(ownerOf(file)) && this.ageMs(file) < 10000) return false; // empty and fresh = its owner is mid-write
      try { fs.unlinkSync(file); } catch {}
      return true;
    } finally {
      try { fs.rmdirSync(mutex); } catch {}
    }
  }

  private ageMs(file: string): number {
    try { return Date.now() - fs.statSync(file).mtimeMs; } catch { return Infinity; }
  }

  private releaser(file: string): ReleaseSlot {
    held.add(file);
    if (!exitHooked) {
      exitHooked = true;
      process.on('exit', () => { for (const f of held) try { fs.unlinkSync(f); } catch {} });
    }
    let done = false;
    const beat = setInterval(() => { try { const now = new Date(); fs.utimesSync(file, now, now); } catch {} }, HEARTBEAT_MS);
    beat.unref();
    return () => {
      if (done) return;
      done = true;
      clearInterval(beat);
      held.delete(file);
      try { fs.unlinkSync(file); } catch {}
    };
  }
}

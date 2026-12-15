import { childEnv } from './workerSecrets';
import { execFile } from 'child_process';
import { randomUUID } from 'crypto';
import { join } from 'path';

export interface ProcessOwner { token: string; blocked(reason: string): void }
const pause = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms));

/** The helper parses kernel environment boundaries; no argv/environment text enters Node or logs. */
async function ownedPids(token: string, pid?: number): Promise<number[]> {
  if (process.platform !== 'darwin' || process.getuid?.() === undefined) throw new Error('unsupported environment reader');
  const env = { ...childEnv(), SANTA_OWNER_SCAN: randomUUID() };
  delete (env as NodeJS.ProcessEnv).SANTA_TASK_OWNER;
  const text = await new Promise<string>((resolve, reject) => {
    const child = execFile(process.env.SANTA_OWNER_READER || join(__dirname, 'process-owner'), [],
      { env, encoding: 'utf8', timeout: 5000, killSignal: 'SIGKILL', maxBuffer: 1024 * 1024 }, (err, stdout, stderr) => {
        if (err) {
          // Accept only the helper's numeric diagnostic, never arbitrary subprocess output/errors.
          const detail = /^process environment unreadable pid=\d+ errno=\d+\n$/.test(stderr) ? `: ${stderr.trim()}` : '';
          reject(new Error(`${typeof err.code === 'string' ? err.code : `reader exit ${err.code ?? 'timeout'}`}${detail}`));
        } else resolve(stdout);
      });
    // The task identifier goes through stdin, never argv, the helper's env, or runner messages.
    child.stdin!.on('error', () => {}); // execFile's callback reports spawn/early-exit failures.
    child.stdin!.end(token + '\n');
  });
  const lines = text.trimEnd().split('\n');
  if (lines.shift() !== 'OWNER_SCAN_V1' || lines.pop() !== 'END') throw new Error('process environments unavailable or truncated');
  const found: number[] = [];
  for (const line of lines) {
    const row = /^PID (\d+)$/.exec(line);
    if (!row) throw new Error('invalid ownership reader response');
    const id = Number(row[1]);
    if (!Number.isSafeInteger(id) || id <= 1 || id === process.pid) throw new Error('invalid ownership identity');
    if (pid === undefined || id === pid) found.push(id);
  }
  return found;
}

/** An exited root can leave unsampled, reparented setsid tools. Their inherited token survives that. */
export async function drainProcessOwner(owner: ProcessOwner): Promise<void> {
  const termAt = new Map<number, number>();
  let reported = '', empty = false;
  for (;;) {
    try {
      const pids = await ownedPids(owner.token);
      if (!pids.length) {
        // Repeat after yielding: a child forked during the preceding enumeration is included.
        if (empty) return;
        empty = true;
      } else {
        empty = false;
        for (const pid of pids) {
          const sent = termAt.get(pid);
          if (sent !== undefined && Date.now() - sent < 1500) continue;
          // Revalidate exact ownership immediately before signalling; never signal by process name/group.
          if (!(await ownedPids(owner.token, pid)).includes(pid)) continue;
          try { process.kill(pid, sent === undefined ? 'SIGTERM' : 'SIGKILL'); }
          catch (err: any) { if (err.code !== 'ESRCH') throw new Error(`signal ${err.code || 'failed'}`); }
          if (sent === undefined) termAt.set(pid, Date.now());
        }
      }
      reported = '';
    } catch (err: any) {
      empty = false;
      const reason = `ownership sweep blocked: ${err.message}; retaining exclusive lock (retrying)`;
      if (reason !== reported) { owner.blocked(reason); reported = reason; }
      await pause(975);
    }
    await pause(25);
  }
}

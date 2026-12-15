import * as fs from 'fs';
import * as path from 'path';
import { randomUUID } from 'crypto';
import { ChildProcess } from 'child_process';
import { santaworkHome } from './configBootstrap';

interface RunnerInput { args: string[]; tasks: any[] }
const inputDir = () => path.join(santaworkHome(), 'runner-inputs');

/** Only the short-lived launcher sees --task in argv; the detached runner gets an opaque path. */
export function writeRunnerInput(input: RunnerInput): string {
  const dir = inputDir();
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  fs.chmodSync(dir, 0o700);
  const file = path.join(dir, `${randomUUID()}.json`);
  // Opening separately distinguishes an owned partial write from an exclusive-create collision.
  const fd = fs.openSync(file, 'wx', 0o600);
  try { fs.writeFileSync(fd, JSON.stringify(input)); }
  catch (error) { fs.rmSync(file, { force: true }); throw error; }
  finally { fs.closeSync(fd); }
  return file;
}

/** Consume before validating/running tasks so even a rejected request leaves no handoff file. */
export function readRunnerInput(file: string): RunnerInput {
  if (path.dirname(file) !== inputDir() || !/^[0-9a-f-]{36}\.json$/.test(path.basename(file))) {
    throw new Error('invalid runner input path');
  }
  try { return JSON.parse(fs.readFileSync(file, 'utf8')) as RunnerInput; }
  // Unlink is the ACK: if the launcher revoked the file during our read, do not run the input.
  finally { fs.unlinkSync(file); }
}

export class RunnerInputSignalError extends Error {
  constructor(readonly signal: NodeJS.Signals, readonly exitCode: number) {
    super(`launch cancelled: launcher received ${signal} before the runner read its input`);
  }
}

/** The launcher owns cleanup until consume-on-read, not merely the OS spawn event.
 * After consumption, retain signal handlers for the short-lived launcher's lifetime:
 * an ACK poll can run before an already queued OS signal is dispatched by Node.
 */
export function waitForRunnerInput(child: ChildProcess, file: string,
  onLateSignal: (signal: NodeJS.Signals) => void): Promise<NodeJS.Signals | undefined> {
  const configured = Number(process.env.SANTA_RUNNER_HANDOFF_TIMEOUT_MS);
  const timeoutMs = Number.isFinite(configured) && configured > 0 ? configured : 30_000;
  return new Promise((resolve, reject) => {
    let settled = false, consumed = false, delivered = false;
    let consumedSignal: NodeJS.Signals | undefined;
    const acknowledge = (signal?: NodeJS.Signals) => {
      consumed = true;
      consumedSignal = signal;
      // Signal watchers are unreferenced. Keep the loop alive through a poll phase
      // before returning the receipt; one immediate may run in this same iteration.
      setImmediate(() => setImmediate(() => { delivered = true; resolve(consumedSignal); }));
    };
    const signals = { SIGINT: 130, SIGTERM: 143, SIGHUP: 129 } as const;
    const handlers = Object.entries(signals).map(([signal, code]) => {
      const handler = () => {
        if (delivered) onLateSignal(signal as NodeJS.Signals);
        else if (consumed) consumedSignal = signal as NodeJS.Signals;
        else finish(new RunnerInputSignalError(signal as NodeJS.Signals, code));
      };
      process.on(signal, handler);
      return { signal, handler };
    });
    const finish = (error?: Error) => {
      if (settled) return;
      settled = true;
      clearInterval(poll); clearTimeout(deadline);
      child.removeListener('exit', onExit); child.removeListener('error', onError);
      if (error) {
        // Unlink arbitrates the deadline/read race: only one process can consume/revoke the file.
        try { fs.unlinkSync(file); }
        catch (cleanup: any) {
          if (cleanup.code === 'ENOENT') {
            acknowledge(error instanceof RunnerInputSignalError ? error.signal : undefined);
            return;
          }
          error.message += `; input cleanup failed (${cleanup.code})`;
        }
        for (const { signal, handler } of handlers) process.removeListener(signal, handler);
        reject(error);
      } else acknowledge();
    };
    const onExit = (code: number | null, signal: NodeJS.Signals | null) => {
      finish(fs.existsSync(file) ? new Error(`runner exited before reading its input (${signal || `code ${code}`})`) : undefined);
    };
    const onError = (error: Error) => finish(error);
    child.once('exit', onExit); child.once('error', onError);
    const poll = setInterval(() => { if (!fs.existsSync(file)) finish(); }, 25);
    const deadline = setTimeout(() => {
      // Recheck at the deadline: consumption may have happened since the last poll.
      finish(fs.existsSync(file) ? new Error(`runner did not read its input within ${timeoutMs / 1000}s`) : undefined);
    }, timeoutMs);
    if (child.exitCode !== null || child.signalCode !== null) onExit(child.exitCode, child.signalCode);
  });
}

/** Crash recovery: only our old regular UUID files, never symlinks or recent sibling inputs. */
export function sweepRunnerInputs(): void {
  const dir = inputDir(), cutoff = Date.now() - 10 * 60_000;
  let removed = 0;
  try {
    for (const name of fs.readdirSync(dir)) {
      if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.json$/.test(name)) continue;
      try {
        const file = path.join(dir, name), stat = fs.lstatSync(file);
        if (stat.isFile() && stat.mtimeMs < cutoff) { fs.unlinkSync(file); removed++; }
      } catch (error: any) {
        if (error.code !== 'ENOENT') console.warn(`⚠️ Runner input sweep failed: ${error.code || 'unknown'}`);
      }
    }
  } catch (error: any) {
    if (error.code !== 'ENOENT') console.warn(`⚠️ Runner input sweep unavailable: ${error.code || 'unknown'}`);
  }
  if (removed) console.info(`🧹 removed ${removed} stale runner input file(s)`);
}

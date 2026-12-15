import { childEnv } from './workerSecrets';
import { spawn } from 'child_process';
import { trackChild } from './childRegistry';

/** Preparation owns real child groups too: bounded pipes, hard timeout and runner-shutdown cleanup. */
export function preparationProcess(file: string, args: string[], cwd?: string): Promise<string> {
  return new Promise((resolve, reject) => {
    const child = spawn(file, args, { cwd, env: childEnv(), detached: true, stdio: ['ignore', 'pipe', 'pipe'] });
    const lifetime = trackChild(child, false);
    const stdout: Buffer[] = [], stderr: Buffer[] = [];
    let bytes = 0, done = false;
    const finish = async (error?: Error) => {
      if (done) return;
      done = true; clearTimeout(timer);
      await lifetime.gone;
      if (error) reject(error); else resolve(Buffer.concat(stdout).toString('utf8'));
    };
    const stop = (code: string) => {
      if (child.pid) { try { process.kill(-child.pid, 'SIGKILL'); } catch { /* child already exited */ } }
      child.stdout.destroy(); child.stderr.destroy();
      finish(Object.assign(new Error(`${file} preparation: ${code}`), { code }));
    };
    const timer = setTimeout(() => stop('ETIMEDOUT'), 120_000);
    const collect = (stream: Buffer[], chunk: Buffer) => {
      bytes += chunk.length;
      if (bytes > 1024 * 1024) stop('ENOBUFS'); else stream.push(chunk);
    };
    child.stdout.on('data', chunk => collect(stdout, chunk));
    child.stderr.on('data', chunk => collect(stderr, chunk));
    child.once('error', finish);
    child.once('close', (code, signal) => finish(code === 0 ? undefined : Object.assign(
      new Error(`${file} preparation exited ${code ?? signal}`), { code, signal, stderr: Buffer.concat(stderr).toString('utf8') })));
  });
}

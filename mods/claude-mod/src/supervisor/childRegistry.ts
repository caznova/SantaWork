import { writeSync } from 'fs';
import { cleanupPrivatePrompts } from './privatePrompts';
import { drainProcessOwner, ProcessOwner } from './processOwner';
import { killProcessTree, mergeProcessTrees, processTreeGone, snapshotProcessTree, SignalledTree } from './processTree';

/** Entries remain live through child exit AND disappearance of its entire sampled tree. */
interface ChildLifetime { sample(): void; signal(sig: NodeJS.Signals): SignalledTree; gone: Promise<void> }
const live = new Set<ChildLifetime>();
let hooked = false;
export interface RunnerShutdown { signal: NodeJS.Signals; at: string; exitCode: number }
let shutdown: Readonly<RunnerShutdown> | undefined;
const listeners = new Set<() => void>();
export const runnerShutdown = (): Readonly<RunnerShutdown> | undefined => shutdown;

/** Synchronous notification: state/attempts must reach disk before workers are killed or the runner exits. */
export function onRunnerShutdown(listener: () => void): () => void {
  listeners.add(listener);
  if (shutdown) listener();
  return () => { listeners.delete(listener); };
}

function killLive(sig: NodeJS.Signals): void {
  for (const child of live) child.signal(sig);
}

/** Install at foreground runner start, not only after the first worker exists. */
export function installRunnerSignalHandlers(): void {
  if (hooked) return;
  hooked = true;
  process.on('exit', () => killLive('SIGKILL'));
  const signals: [NodeJS.Signals, number][] = [['SIGINT', 2], ['SIGTERM', 15], ['SIGHUP', 1]];
  for (const [signal, n] of signals) {
    process.on(signal, () => {
      if (shutdown) return;
      shutdown = Object.freeze({ signal, at: new Date().toISOString(), exitCode: 128 + n });
      try { writeSync(2, `runner: received ${signal} at ${shutdown.at}; stopping ${live.size} worker(s)\n`); } catch { /* closed stderr */ }
      for (const listener of listeners) {
        try { listener(); }
        catch { try { writeSync(2, 'runner: shutdown persistence callback failed\n'); } catch { /* closed stderr */ } }
      }
      killLive('SIGTERM');
      setTimeout(async () => {
        killLive('SIGKILL');
        // A signal being sent is not death confirmation. Keep the runner/lock owner alive
        // while children drain, including detached tool groups and children added on shutdown.
        while (live.size) await Promise.all([...live].map(child => child.gone));
        cleanupPrivatePrompts(); process.exit(128 + n);
      }, live.size ? 1500 : 0);
    });
  }
}

export function trackChild(child: { pid?: number; once(event: string, cb: () => void): unknown }, installHandlers = true,
                           owner?: ProcessOwner): ChildLifetime {
  if (installHandlers) installRunnerSignalHandlers();
  const pid = child.pid;
  if (!pid) return { sample() {}, signal: () => ({ pgids: [], pids: [] }), gone: Promise.resolve() };
  let tree = installHandlers ? snapshotProcessTree(pid) : { processes: [], runnerPgid: 0 };
  let exited = false, finished = false, escalation: NodeJS.Timeout | undefined;
  let resolve!: () => void;
  const lifetime: ChildLifetime = {
    gone: new Promise<void>(done => { resolve = done; }),
    sample() { if (!finished) tree = mergeProcessTrees(tree, snapshotProcessTree(pid, tree)); },
    signal(sig) {
      if (finished) return { pgids: [], pids: [] };
      lifetime.sample();
      const result = killProcessTree(pid, sig, tree);
      if (sig === 'SIGTERM' && !escalation) escalation = setTimeout(() => lifetime.signal('SIGKILL'), 1500);
      return result;
    },
  };
  if (hooked) live.add(lifetime); // metadata probes alone must not install runner exit policy
  const onExit = async () => {
    if (exited) return;
    exited = true;
    if (escalation) clearTimeout(escalation);
    if (!await processTreeGone(pid, tree)) {
      lifetime.signal('SIGKILL'); // successful roots can leave tools holding pipes or separate groups
      while (!await processTreeGone(pid, tree)) await new Promise(done => setTimeout(done, 25));
    }
    // Exclusive ownership is independent of ancestry/sampler timing. Keep this entry registered
    // through the final sweep so orderly shutdown cannot exit and make its lock reclaimable.
    if (owner) await drainProcessOwner(owner);
    finished = true; live.delete(lifetime); resolve();
  };
  child.once('exit', onExit);
  child.once('close', onExit); // spawn failure / test doubles that only emit close
  if (shutdown) lifetime.signal('SIGKILL');
  return lifetime;
}

export function liveChildCount(): number { return live.size; }

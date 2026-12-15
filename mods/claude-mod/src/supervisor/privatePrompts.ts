import { unlinkSync } from 'fs';

// Async attempt settlement cannot run after process.exit (including SIGTERM escalation).
const files = new Set<string>();
let hooked = false;
export function registerPrivatePrompt(file: string): void {
  files.add(file);
  if (!hooked) { hooked = true; process.on('exit', cleanupPrivatePrompts); }
}
export function unregisterPrivatePrompt(file: string): void { files.delete(file); }

/** Best effort, synchronous, and safe to repeat before forced exit and in the exit hook. */
export function cleanupPrivatePrompts(): void {
  for (const file of files) {
    try { unlinkSync(file); files.delete(file); }
    catch (err: any) {
      if (err.code === 'ENOENT') files.delete(file);
      // Retain failed paths for the exit hook's retry; cleanup must never prevent shutdown.
    }
  }
}

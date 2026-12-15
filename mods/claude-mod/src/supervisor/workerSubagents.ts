import * as fs from 'fs';
import { loadTemplate } from '../harness/harnessRuntime';

/** Launch-local only: never approve a call or weaken the host's permission rules. */
export function scopeWorkerSubagent(event: { tool_name?: string; tool_input?: Record<string, unknown> }): object {
  if (!['Agent', 'Task'].includes(event.tool_name || '') || !event.tool_input) return {};
  const { isolation, ...input } = event.tool_input;
  return { hookSpecificOutput: {
    hookEventName: 'PreToolUse',
    updatedInput: { ...input, run_in_background: false },
    additionalContext: loadTemplate('prompts').workerSubagents,
  } };
}

if (require.main === module) {
  try {
    process.stdout.write(JSON.stringify(scopeWorkerSubagent(JSON.parse(fs.readFileSync(0, 'utf8')))));
  } catch {
    process.stderr.write('Cannot scope swarm subagent input; delegation blocked.\n');
    process.exitCode = 2;
  }
}

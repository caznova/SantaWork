import * as crypto from 'crypto';

/**
 * Hook-side attestations for the Knowledge Gate (docs/knowledge-gate-design.md §6, Phase C).
 * A hook process reports which path produced a `remember`: the operator typing /santaclaude:remember
 * (human_typed) or a Bash tool call by the boss model, a subagent or a swarm worker (hook_attested).
 * The gate binds it to the proposal by mem_id or by the normalized text hash.
 */

export interface RememberArgs { text: string; kind: string; important: boolean; supersedes: string[] }

/** The `remember` CLI's argument grammar, shared by the CLI and the prompt hook so both see the same text. */
export function parseRememberArgs(args: string[]): RememberArgs {
  let important = false, kind = 'fact';
  const words: string[] = [], supersedes: string[] = [];
  for (let i = 0; i < args.length; i++) {
    if (args[i] === '--important' || args[i] === '--shared') important = true;
    else if (args[i] === '--kind') kind = args[++i] || 'fact';
    else if (args[i] === '--supersedes') supersedes.push(...(args[++i] || '').split(','));
    else words.push(args[i]);
  }
  return { text: words.join(' ').trim(), kind, important, supersedes: [...new Set(supersedes)] };
}

/** Same as the gate's checks.normalize (NFKC, lower-case, whitespace collapsed), then sha256. */
export function textSha(text: string): string {
  const norm = text.normalize('NFKC').toLowerCase().split(/\s+/).filter(Boolean).join(' ');
  return crypto.createHash('sha256').update(norm, 'utf8').digest('hex');
}

/**
 * Split like a POSIX shell does for `node ... remember $ARGUMENTS` (quotes and backslashes; no expansion).
 * The command's `!` line hands the typed arguments to the shell, so this is what the CLI receives.
 */
export function shellWords(s: string): string[] {
  const out: string[] = [];
  let cur = '', inWord = false, quote: '"' | "'" | null = null;
  for (let i = 0; i < s.length; i++) {
    const c = s[i];
    if (quote === "'") { if (c === "'") quote = null; else cur += c; continue; }
    if (quote === '"') {
      if (c === '"') quote = null;
      else if (c === '\\' && i + 1 < s.length && '"\\$`\n'.includes(s[i + 1])) cur += s[++i];
      else cur += c;
      continue;
    }
    if (c === "'" || c === '"') { quote = c; inWord = true; continue; }
    if (c === '\\' && i + 1 < s.length) { cur += s[++i]; inWord = true; continue; }
    if (/\s/.test(c)) { if (inWord) { out.push(cur); cur = ''; inWord = false; } continue; }
    cur += c; inWord = true;
  }
  if (inWord) out.push(cur);
  return out;
}

/** Parse a user-typed remember command for any supported harness. */
export function rememberFromPrompt(prompt: string): RememberArgs | null {
  const m = prompt.match(/^(?:\/(?:santaclaude:)?(?:santa-)?remember|\$santa-remember)(?:\s+([\s\S]*))?$/);
  if (!m) return null;
  const args = parseRememberArgs(shellWords(m[1] || ''));
  return args.text ? args : null;
}

const REMEMBER_CMD = /index\.js["']?\s+remember\b/;
const SAVED = /saved (mem_[0-9a-f]{16})\b/;

/** For a finished Bash tool call that ran `remember` and saved a memory: the attestation body. */
export function attestationForToolCall(hook: any, role: string, agentId: string, sessionId: string): any | null {
  if (!['Bash', 'run_command', 'shell'].includes(hook?.tool_name)) return null;
  const command = String(hook?.tool_input?.command ?? hook?.tool_input?.CommandLine ??
    hook?.args?.CommandLine ?? hook?.args?.command ?? '');
  if (!REMEMBER_CMD.test(command)) return null;
  const out = typeof hook?.tool_response === 'string' ? hook.tool_response : JSON.stringify(hook?.tool_response ?? '');
  const m = out.match(SAVED);
  if (!m) return null;
  const actor = role === 'boss' ? 'boss_model' : role === 'swarm' ? 'swarm' : 'subagent';
  return {
    kind: 'hook_attested', actor_kind: actor, session_id: sessionId.slice(0, 100) || undefined,
    agent_id: agentId.slice(0, 100), agent_type: actor === 'subagent' ? String(hook?.agent_type || role).slice(0, 100) : undefined,
    mem_id: m[1],
  };
}

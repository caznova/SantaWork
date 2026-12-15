# Claude Subscription Swarm Subagents

> 🌐 **Language:** **English** | [ภาษาไทย](th/worker-subagents.md)

> **Scope note:** This document covers swarm worker subagent scoping for **native Claude subscription workers (`provider: "claude"`) only**. In SantaWork v2, `engine_policy.default_cli` selects **`pi`** or **`maki`** only for Custom Provider API models (`claude` is not a selectable Backend Worker Harness, while remaining a first-class native subscription model provider alongside `agy` and `muse`). For the full multi-CLI worker architecture (`pi`, `maki`, `claude`, `agy`, `muse`) and editable `Pi`/`Maki` binary paths in **Models → Pools (`#/pool`)**, see [backends.md](backends.md) — `maki` disallows its native `task*` subagent tools outright in headless workers, and `pi`, `agy`, and `muse` have no SantaWork subagent scoping hook.

Native `claude` workers retain `Agent`/`Task` and the signed-in Claude subscription's subagent model routing (with `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, and `ANTHROPIC_API_KEY` cleared so custom endpoints never override subscription auth). Each worker already runs inside its own isolated task worktree. A nested `isolation: "worktree"` causes Claude Code to reject writes and git commands aimed at the parent task worktree, even under `bypassPermissions`; this is Claude Code's native worktree guard, not OS sandboxing.

The runner supplies session-local `--settings` with a synchronous `PreToolUse` hook matching `Agent|Task` (`timeout: 5`, `onFailure: "block"`, Claude Code 2.1.295+). `workerSubagents.js` (`mods/claude-mod/src/supervisor/workerSubagents.ts`) strips the optional `isolation` field, forces `run_in_background: false`, and attaches `additionalContext` reminding subagents to share the task worktree. It returns `updatedInput` rather than an allow decision, so existing deny rules and hooks still apply. Invalid hook input exits with code `2`. No user settings, sandbox allowlists, or credentials are modified. Do not use a custom agent definition that forces its own isolation; built-in `general-purpose`/`Explore` agents are the verified path.

`EnterWorktree`, `ExitWorktree`, and `Workflow` are disabled via `--disallowedTools`. The worker prompt requires non-overlapping delegated files and a single blocker report instead of re-delegating denied writes. Wall-clock timeouts (`idleTimeoutMinutes` and `maxDurationMinutes`) bound in-flight subagents and relay attempts by default; an explicit per-attempt turn cap (`--max-turns <N>`) is opt-in via task spec `maxTurns` or `SANTA_WORKER_MAX_TURNS` (per attempt, not a pipeline budget or per-subagent turn limit) to bound chatty parent delegation loops that could evade the idle watchdog.

Verified on macOS Claude Code 2.1.301 using the real `workerLaunch`, native `claude/haiku` subscription routing, low effort, and a disposable linked git worktree:

- Old launcher + `Agent` isolation: native cross-worktree write denial, no file staged.
- New launcher: subagent `Write` and `git add` succeed in the task worktree.
- Adversarial probe with the new preamble removed and explicit isolation requested: hook still scopes the subagent; only the fixture root and task worktree exist, and `proof.txt` is staged.

`tests/worker_subagents.test.js` exercises the real launch argv and executes the built hook with stdin; it fails against the old launcher. Live probes are excluded from offline CI because they consume model calls and require configured authentication.

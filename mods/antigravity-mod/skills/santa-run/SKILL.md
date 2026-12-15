---
name: santa-run
description: >-
  🚀 Launch a SantaClaude parallel worker DAG swarm (`fast` / `pinned` pools with automatic relay failover).
  Use when the user runs `/santa-run`, `/santa run` or asks to dispatch a SantaClaude worker swarm.
---

# SantaClaude Run Swarm (`/santa-run`)

Launch a parallel multi-model worker DAG pipeline (`claude` / `pi` / `maki` / `agy` / `muse` workers in isolated Git worktrees).

## Swarm Condition (auto-dispatch)

Dispatch with this skill automatically — WITHOUT asking whether to use a normal prompt or the swarm, and WITHOUT waiting for the owner to type `/santa-run` — ONLY when work genuinely benefits from parallel or isolated execution:

1. **2+ independent parallelizable subtasks** in separate Git worktrees, or a multi-stage pipeline (`llm_worker` + `script_only` checks + `main-checkout` land).
2. Large **5+ file** cross-subsystem refactors spanning multiple layers/services.
3. The owner explicitly requests a swarm.

Keep simple 1–4 file single-task changes direct (no 1-task swarm overhead) and follow YAGNI / minimal diff. Native multi-agent fan-out (`swarm`, `run_workflow`, `invoke_subagent (TypeName: self on branch/share)`) is blocked in project sessions — the swarm is the only fan-out. Write concise specs under the session's plans dir with non-overlapping scope and concrete acceptance criteria (attach `"goalId"`/`"milestoneId"` or `--goal`/`--milestone` when working on a Goal). Scope identifies files to inspect, not permission to commit.

## Arguments

`<spec.json> [--resume <pipelineId>] | --task "<prompt>" [--after <pipelineId>] [--mode fast|pinned] [--parallel N]`

## Execution Protocol (detached launch; Antigravity's Reactive Wakeup when applicable)

1. **Launch the detached swarm** via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`):

   ```sh
   node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" run <spec.json>
   ```

   - A malformed spec fails immediately on the spot.
   - A valid spec spawns a detached runner (`--foreground --pipeline-id <pipelineId>`) and returns a **launch receipt** immediately (`Pipeline: ... [<pipelineId>]`, `Runner: pid ...`, `Log: ...`, and the `wait <pipelineId>` command) — **not** the final worker results.

2. **After the launch receipt:** In Dashboard Chat with no watcher: No watcher is available. Run `node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" wait <pipelineId>` in the foreground with sufficient timeout. If interrupted, check `status` directly; verify completion before ending the turn. In Dashboard Chat with a registered watcher: skip `wait <pipelineId>` altogether, report pipelineId in the session's response language, and END TURN immediately. The pipeline watcher wakes only the registered owner session with `[Pipeline <id> finished: <status>]` while keeping the session idle for Agent Mail. In standalone CLI only: Immediately launch `node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" wait <pipelineId>` by calling `run_command` with **`WaitMsBeforeAsync: 500`** and **`IsDaemon: false`**, report pipelineId in the session's response language, and END TURN (no polling loops).
   - Include the runner `pid` and log path in the report; include [Mission Control](sidecar://santaclaude/mission_control/) (`http://127.0.0.1:19898`) if helpful. Never poll in a loop or schedule timers.

3. **On completion**, verify pipeline state via `run_command`:
     ```sh
     node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" status
     ```
   - Confirm every task shows `COMPLETED` before reporting success.
   - For failures, read the task log with `read_file` and explain why before proposing any fix.

Persisted task logs at `~/.santawork/runs/<pipelineId>/<taskId>.log` redact credentials, prefix stderr with `[ERR] ` and include attempt headers and exit footers. Claude and Maki `stream_event` (`--include-partial-messages`) and Pi `message_update` (except `thinking_end`) count for liveness but are filtered from persisted stdout. Agy `step_update` and Muse `run.output.delta` are retained. A single record over 8 Mi UTF-16 code units is replaced by an omission marker. The receipt's log path holds the runner dashboard render, not task output.

Verify real outputs (.worktrees/, <taskId>.summary.json/.log, git diff, test output and requested artifacts — never trust worker claims alone).
Read `<taskId>.summary.json` first (`status`/`wait` point to it): an atomic 0600 outcome record with task id/title,
status/reason, timestamps/duration, each attempt's provider/model/pool/outcome/exit code/duration/reason,
worktree path/kept flag, handoff line, last 10 live-log lines, final result (max 4,000 chars), and log path.
Prompts and environment values are not serialized; prompt-derived inline titles become task ids. A failed
summary write warns without failing the task. When a task failed, use its summary/log to report why before proposing a fix.

## Spec & Pool Routing Reference

```json
{
  "name": "feature-pipeline",
  "tasks": [
    {
      "id": "impl-auth",
      "title": "Implement auth validator",
      "type": "llm_worker",
      "prompt": "...",
      "job": "backend",
      "skills": [],
      "dependsOn": [],
      "scope": ["src/auth/"]
    }
  ]
}
```

At runner startup, asynchronous best-effort maintenance prunes run directories and runner `.log` files whose
mtime is older than `engine_policy.runs_retention_days` (default 30). Live/unknown runners and `resumedFrom`
sources referenced by retained pipeline states are protected. Symlinks are not followed; failures warn.
One pass per runner is limited to 2 seconds / 5,000 inspected entries; remaining work waits for a later run.
Concurrent pruners use an exclusive lock; a crash can leave `.prune-lock` requiring operator inspection/removal.
Dispatch never awaits this maintenance; existing pipeline-state retention is separate.

Chain pipelines with top-level `"after": ["<pipelineId>", ...]` or repeatable `run <spec.json> --after <id>`
(merged with the spec list, at most 20 ids, each with an existing pipeline state file; never this pipeline's own id).
Use `after` instead of a polling task: the runner checks every 2 seconds before preparing any task, without
occupying a `maxParallel` slot or spawning an LLM/shell poller. Status/dashboard live lines say
`⏳ waiting for pipeline <id> (<status>)`; cancellation still works during the wait.
Top-level `"afterPolicy": "completed"` (default) blocks tasks if any upstream failed, was cancelled, or its
runner died. `"finished"` starts after all upstreams end regardless of outcome and logs each final status.
A dead runner is recognized only after its state has gone untouched for 30 seconds (launcher handoff grace).

Wait for several pipelines with `wait <id> [<id> ...] [--any] [--timeout <seconds>] [--interval <ms>]`.
The default waits for all; `--any` selects the first observed terminal pipeline (argument order breaks ties).
`wait` normally prints each selected summary. For an owner notification already handled or pending, it prints a notice instead;
use `status` for recent results or `status --all` for retained results older than 2 hours. `status` and `wait` acknowledge printed terminal results for legacy snapshots, not foreign-owned ones.
For owned work, `status` never acknowledges; successful owner `wait`, SessionStart or watcher delivery can settle the claim.
SessionStart does not acknowledge legacy or omitted results. A shared timeout leaves unfinished pipelines unacknowledged,
but eligible terminal summaries printed in the same call still count. Only selected pipelines affect the exit code.
Single-id output/exit codes are unchanged: 0 completed, 1 failed/cancelled, 2 usage/missing state,
3 runner gone, 124 timeout. With several ids, timeout takes precedence; otherwise the first non-zero code
in argument order wins. Defaults remain 12 hours / 2 seconds. Unknown ids are rejected before waiting.

Continue earlier work: set a task's `"continueWorktree": true` (boolean) to reuse its existing task worktree
without resetting HEAD, its branch, or uncommitted files; absent paths are created normally, foreign directories refused.
`run <spec.json> --resume <pipelineId>` creates a new pipeline with `resumedFrom`: completed tasks are skipped,
all others continue their worktrees. Supply exactly the same task ids; prompts are re-read from the spec, not state.
Resume refuses a live previous runner, missing state, and inline `--task`. A reused LLM worktree gets a bounded
handoff (recent commits/status, plus previous outcome and log path for resume); script tasks only reuse the worktree.
`run` has no `--from`, `--add`, or `--drop` option. To change the task set, edit the spec and launch a new pipeline without `--resume`.
Finished state files expire after `engine_policy.pipeline_retention_days` (default 30 days); retain the spec and use `continueWorktree` if state is gone.

Start from upstream commits: set `"base": "<taskId>"` to another task in this spec. It is automatically added
to `dependsOn` if missing; self/unknown/non-string bases and either task using `worktree: "none"` are launch errors.
A fresh worktree starts at that completed task's final `headSha`, never silently at main when the SHA is missing
(including older resumed state). Uncommitted upstream changes are not carried; the task log warns.
An existing worktree reused by `continueWorktree` / `--resume` wins, with a `base ... not applied` log line.
LLM prompts identify the applied SHA, upstream id, and commits ahead of the main checkout's HEAD.
Completed git tasks record `headSha` and `hasUncommittedChanges` in their summary and pipeline state, and pin
`refs/santaclaude/<pipelineId>/<taskId>` before worktree cleanup so their commits survive removal and GC.
These refs are retained until explicitly deleted; run-log/state retention does not prune them.

LLM workers receive one combined context block for direct dependencies, treated as data, not instructions.
Completed tasks contribute id, status, SHA if available, summary path and up to 1,500 characters of final result.
With `"onUpstreamFailure": "run"`, failed tasks contribute their last live-log line, log path and retained worktree path if available.
The combined block is capped at 6,000 characters; later entries may be truncated or omitted. Resume retains completed results and original summary paths. Script commands are unchanged.

Watchers/deploy/ops tasks may set `"worktree": "none"` (the only accepted value). They get no git checkout or
build caches: cwd is a fresh private 0700 `~/.santawork/scratch/<pipelineId>/<taskId>` directory and
`SANTA_REPO` points to the main checkout for explicit repository access. An empty scratch directory is removed
at task end; non-empty scratch is kept and its path logged. This is not an access-control sandbox.
`continueWorktree: true`, or `--resume` of a task that previously had a worktree, is a launch error with this mode.
Ready tasks prepare asynchronously, at most four at once, without blocking running workers' timers.

Serialize tasks on this host with `"exclusive": "<key>"` (1–64 letters, digits, `_`, `.`, or `-`), or
`"exclusive": true` for the shared `default` key. Omit the field for ordinary parallel execution.
Use `"exclusive": "main-checkout"` for land tasks and a host key (e.g. `"deploy-prod"`) for deploys.
The key is shared by all pipelines using the same HOME, including tasks in one pipeline; different keys
can run concurrently. After dependencies finish, a waiter shows `⏳ waiting for exclusive "<key>" held by <pipelineId>/<taskId>`
without preparing a worktree or occupying a parallel slot. Other ready tasks continue and waiters remain cancellable.
Locks live at `~/.santawork/locks/exclusive-<key>/owner.json`. Completion, failure, cancel and orderly shutdown
wait for process cleanup before releasing. Every script/LLM attempt gets a unique, non-secret `SANTA_TASK_OWNER`
environment token. The runner never interpolates it into prompts, argv or its own log lines; a task's own
output may contain this opaque, non-secret identifier (including persisted summaries and upstream results).
Exclusive attempts sweep same-user process environments, so short-lived holders' detached/reparented tools
are found even between sampler ticks. On macOS, a helper reads `KERN_PROCARGS2`, skips argv by argc, and matches
only a complete `SANTA_TASK_OWNER=<token>` environment entry; labels in argv or other variables' values do not
confer ownership. `npm run build` builds the helper with the existing `/usr/bin/clang` (no package install).
Remaining tools receive TERM, then KILL after 1500 ms; settlement and shutdown wait until the sweep is empty.
Sweeps are async and bounded, so sibling watchdogs keep running. An unavailable reader, unreadable same-user
process or invalid response logs `ownership sweep blocked` and retains the lock while retrying; restore reader
access rather than deleting the lock. Other users are excluded before environment reads. `SANTA_OWNER_READER`
overrides the bundled helper for diagnostics/testing; unsupported platforms fail closed.
A process deliberately clearing its environment can escape this cooperative
ownership mechanism (adversarial, out of scope); abrupt runner SIGKILL/crash is not containment.
A crash's lock is reclaimed only after its recorded runner PID is dead, by atomic rename to a retained nonempty
tombstone (prevents concurrent stale reapers from moving a new owner's lock). Missing/invalid owners fail closed;
inspect them manually rather than deleting a possibly live lock. This coordinates one host/HOME, not remote hosts.

Pool choice: leave `--mode` out and let the task's request decide. The REQUEST is fixed at launch —
task `"mode"` (a task `"job"` implies `"mode": "pinned"`; `"job"` together with mode `fast` is a launch
error) > `--mode` > spec `"mode"` > nothing at all (defaults to **pinned** so upstream implementation tasks are never silently demoted to `fast`). The POOL it actually lands in follows the ticks in `mode_routes.enabled`, re-read at every
pick: **pinned** is always enabled and **fast** can be toggled on/off; a requested `fast` pool that is
disabled is remapped to `pinned` and the attempt log says so (`pool: pinned (requested fast, fast disabled)`);
no request at all goes to **pinned**. A running attempt is never killed by a tick change; the next relay re-resolves.

How each pool picks and where effort comes from (inspect with `/santa-pool`):
- **fast**: plain round-robin in config order; effort comes from the dashboard's fast pool header (`mode_routes.fast.effort`: `low` | `medium` | `high`, default `low` — spec `"effort"` is ignored with a warning).
- **pinned**: **job cards** (`mode_routes.pinned.cards`), where each card holds one or more job `names` that share one `models` list. Each pick draws uniformly at random among eligible unbenched models in the resolved card while avoiding recently failed models (10-minute default TTL, cleared on success); a relay draws from untried models of the **SAME card** (never repeating tried models), and an exhausted card fails the task without falling back to another pool. Set `"effort"` in a spec (`"low"` | `"medium"` | `"high"`, on the task or top-level spec; default `"medium"`) **ONLY for pinned tasks** (any other value is a launch error).
- **Model IDs**: all pools store `agy` and `muse` model IDs as **base names** without an effort suffix (`gemini-4-argon`, `muse-wonder-1.0`). At launch, `claude` gets supported `--effort <e>` values, `pi` uses supported `--thinking` values, `maki` sets supported `always_thinking` values in its isolated config, `muse` gets `--model <base> --reasoning-effort <e>`, and `agy` gets `--model <base>-<e>` (checked against `agy models`; if `<base>-<e>` is not listed by `agy`, that attempt fails with `agy has no <base>-<e>; skipping to the next model` and relays to the next entry in the pool/card). `muse-wonder-1.0` is a native Muse id: use it with `"provider": "muse"`, not `a` (9router does not serve it).
- **Claude models are not swarm models**: `claude-*`, `cc/claude-*`, `anthropic/*` and `vercel/anthropic/*` are dropped from every pool for provider `a` when the config loads, so do not pin one in a spec. `ccd/*` (Claude via API through 9router) is not dropped by cliDenied; do not pin it or put it in a pool/card unless enabled on your gateway. A claude worker's subagents and internal small-model calls still go to `cc/*` via `ANTHROPIC_DEFAULT_*_MODEL`; LLM/agent/worker must never add `vercel/*` models to any pool — only the operator adds them manually in the dashboard web UI pool editor, stored with the full `vercel/<owner>/<model>` id. Claude itself is reached through `cc/*`, never Vercel.

Pinned job: `"job"` may be **any name of any card** (task `"job"` > spec `"job"` > `mode_routes.pinned.default_job`). An unknown job errors and lists configured names grouped by card; a duplicate name across cards errors if named in a spec; a pinned task with no job and no `default_job` fails fast. When `mode_routes.pinned.jev` is true, Jev picks a job **name** across all cards (up to 254 names; option text is `name.description || card.description || name`; only the task title + first 500 prompt characters + option texts are sent), trying 9router first (`/v1/systemone` model `oc/jev-1.13-free`) and falling back to direct TypeSafe (`jev via 9router failed (<reason>) -> typesafe`). A Jev "none" answer falls back to the suggested job, else `default_job`; Jev unavailable/timeout/>254 names falls back the same way and logs `jev unavailable (<reason>) -> job <job>` — Jev alone never stalls or fails a task. When Jev picks a name, the runner logs `jev → <name> (card: <label>, p=<prob>, <ms> ms, via 9router|typesafe)` and uses that card's model list across relays.

Deterministic model failures are shared cooldowns, not permanent pool edits. Only the failed attempt's CLI
stderr, failed terminal-result error text, and explicit API/system error events are diagnostics; ordinary
assistant text, tool inputs/results, user content, and stdout prose never qualify. A diagnostic containing
`requires a newer version of Codex` or `issue with the selected model` benches that exact provider/model
for `engine_policy.model_error_cooldown_minutes` (positive finite number, default **30**), logs
`⏸ [Model Error] … benched from all pools until <ISO> — model error: <line>`, and relays normally.
Later pipelines skip it too. Extend the defaults with `engine_policy.model_error_patterns`: an array of
case-insensitive literal substrings or regex strings starting with `^` and ending with `$` (no `/…/` delimiters;
matched against each trimmed line without `[ERR]`/`❌`). Empty/non-string/over-500-character entries and
invalid regexes are warned about and ignored. Keep patterns specific to deterministic provider errors.
Success, abort/cancel, auth failures, watchdog stalls/budgets, 429/rate-limit/overload/service-unavailable,
5xx/network/timeouts, and usage limits do not trigger this rule, even alongside a matching model phrase;
usage retains its separate cooldown (including 1308 quota errors) and auth retains CLI-wide failover. The harmless
`[claude-code:unrecognized_model]` telemetry is ignored. If all eligible candidates are benched, the runner
still tries a benched model and says so in the attempt liveLog rather than refusing to run.

For a task that needs access beyond its worktree, declare `"needs": ["main-checkout"]` (merge/deploy/push
work that writes the main checkout or rebuilds its dist). Tests that bind a listening socket use
`"needs": ["sockets"]`. Either need automatically excludes muse. You may also specify
`"excludeProviders": ["muse"]` or `"allowProviders": ["a", "agy"]` on an LLM task; both filters apply
at the initial pick and on every relay, in every pool (pinned included). Providers are `a` (9router via `engine_policy.default_cli`: `claude`, `pi` or `maki`; default `claude`),
`agy` and `muse` (each uses its own CLI). If the task pins `"provider"`/`"model"`, that provider must still be eligible; an empty
eligible pool fails fast with `No eligible model in <pool> pool` (and the job name for pinned).

Tasks may opt in to MCP with `"mcpServers": ["brave-search", "firecrawl"]` (unique names matching `[A-Za-z0-9_.-]+`). The runner resolves the allowlist from Claude CLI sources, logs/skips unknown names, and removes the private 0600 config under `~/.santawork/mcp-configs/` after each attempt (a crash can leave it behind).
Claude uses strict config (empty by default). Pi uses isolated `mcp.json` with `builtin:mcp` or `--no-mcp` without a config. Maki converts selected servers to an isolated `mcp.toml` (none by default). Agy and Muse ignore `mcpServers` and use the full synced set.

| Worker CLI | Main checkout writes | Listen sockets |
|---|---|---|
| muse | No — sandbox writes only inside `--workspace` (task worktree) | No |
| claude, pi, maki | Yes | Yes |
| agy | Yes | Yes |

A successful CLI outcome completes the worker attempt but does not prove the requested work is correct. Check the actual results before reporting success.

Build caches: before a task starts, the runner links the main checkout's caches into its worktree — `node_modules` and `.venv` are symlinks into the MAIN checkout when the repo's ignore pattern allows it and private copy-on-write clones otherwise, `Library` is a private copy-on-write clone for LLM tasks; `script_only` tasks (including command tasks) skip it unless they declare `"needs": ["unity"]` (this need does not change provider eligibility), and `CARGO_TARGET_DIR` points at the main checkout's cargo target dir. Do not run `npm ci` / `pip install` inside a task worktree unless a dependency is really missing — it rewrites the shared copy for every worker (a cloned node_modules is yours alone, so a fresh install there is harmless). Cargo may print `Blocking waiting for file lock on build directory` while another worker builds — that is expected, just wait. The runner only shares git-ignored paths and verifies the ignore in the task worktree itself, so the worktree stays clean and is released when the task ends.

LLM tasks may set `"idleTimeoutMinutes": 20` (positive finite number, fractional values allowed) to cap time without a complete stdout stream event; the default is `engine_policy.step_timeout_seconds` (currently 20 minutes). A CPU-busy or silent tool does not reset this clock; the worker and its tool process groups are killed, then the next eligible model is tried.

`maxDurationMinutes` is a wall budget in minutes. A positive value caps the whole LLM task from its start, including slot waits and relays; expiry fails it without another relay. Omitted: `SANTA_DEFAULT_MAX_DURATION_MIN`, then `engine_policy.max_task_duration_minutes`, then 45 minutes. A default of `0` disables the default cap. Explicit task `0` or `null` means unlimited. `script_only` has no default cap: an explicit positive cap limits queue admission, not script execution once admitted.
Budgeted LLM workers receive their absolute deadline and remaining minutes in the prompt on every attempt, plus `SANTA_TASK_DEADLINE` (UTC ISO-8601) and `SANTA_TASK_DEADLINE_MS` (epoch milliseconds). Finish and report by ~85% of the budget. Only explicitly authorized git tasks (`"allowCommit": true` with non-empty `scope`) are prompted to commit WIP. `"readOnly": false` alone is not authorization. Empty or omitted scope, `"readOnly": true` and `"worktree": "none"` always get neutral finish/report guidance. This is guidance, not write isolation; there is no in-flight warning hook yet. Budget expiry (including slot waits), or an idle stall with no relay left, writes a bounded `=== handoff ===` git summary to the task log and a `📦 handoff` live-log line. Worktrees with commits or uncommitted changes are retained at the reported path.

Set per-task `"onUpstreamFailure": "run"` for recovery/report tasks that must run after failed dependencies. The default (or explicit `"cancel"`) still cancels downstream tasks. Only these two values are valid. An operator cancellation always propagates, even through opted-in tasks.

---
name: santa-status
description: >-
  🎅 Show SantaClaude Mission Control status, enabled model pools, and active or recent swarm pipelines in chat.
  Use when the user runs `/santa-status`, `/santa status` or asks for swarm pipeline progress.
---

# SantaClaude Status (`/santa-status`)

Check enabled model pools and active or recently completed (last 2 hours) SantaClaude swarm pipelines.

## Steps

Run `status` via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`):

```sh
node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" status [--all]
```

Summarize the SantaClaude status above for the user briefly: one line per pipeline → name, status
(RUNNING / RUNNER GONE / COMPLETED / FAILED), then per task → model, status, duration; note any relay hand-offs.
If nothing is listed, say there is no pipeline running or recently finished (the last 2 h).
Finished snapshots are normally visible for 2 h. `status --all` shows all retained snapshots (default retention: 30 days, configurable); it cannot recover already-pruned files.
For legacy snapshots without a chat owner, `status` or `wait` acknowledges printed terminal results in `<id>.reported`; SessionStart only reminds you.
For owned snapshots, `status` never acknowledges, and a foreign `wait` prints details without settling the owner's claim.
Only a successful owner notification (watcher, SessionStart or `wait`) acknowledges the result. While pending or already reported,
SessionStart skips it and owner `wait` prints “already handled or pending” instead of the summary; use `status` for recent results or `status --all` for retained results older than 2 hours.
SessionStart shows this repository's running pipelines first, then eligible terminal results newest first, with times, task counts
and `wait <id>` commands. Its 10-line budget includes header and footer. Overflow points to `status --all`; omitted rows are not acknowledged.
A timed-out pipeline is not acknowledged, but eligible terminal summaries printed alongside it still count.
For inherited work owned by another or unknown session, do not expect a wake here; check `status` directly.
For still-running work owned by this session: In Dashboard Chat with no watcher: No watcher is available. Run `node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" wait <pipelineId>` in the foreground with sufficient timeout. If interrupted, check `status` directly; verify completion before ending the turn. In Dashboard Chat with a registered watcher: skip `wait <pipelineId>` altogether, report pipelineId in the session's response language, and END TURN immediately. The pipeline watcher wakes only the registered owner session with `[Pipeline <id> finished: <status>]` while keeping the session idle for Agent Mail. In standalone CLI only: Immediately launch `node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" wait <pipelineId>` by calling `run_command` with **`WaitMsBeforeAsync: 500`** and **`IsDaemon: false`**, report pipelineId in the session's response language, and END TURN (no polling loops).

Optionally surface [Mission Control](sidecar://santaclaude/mission_control/) (`http://127.0.0.1:19898`) so the user can watch the pipelines in Mission Control.

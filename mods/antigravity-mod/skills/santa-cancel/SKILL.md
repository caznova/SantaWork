---
name: santa-cancel
description: >-
  ⛔ Stop a SantaClaude swarm pipeline or a single task with a recorded operator reason.
  Use when the user asks to cancel or stop a running SantaClaude pipeline or task (e.g. `/santa-cancel`, `/santa cancel`).
---

# SantaClaude Cancel (`/santa-cancel`)

Stop an active SantaClaude pipeline or a specific task within it, recording an intentional operator reason without triggering model relay failover.

## Arguments

`<pipelineId> [--task <taskId>] --reason "<text>"`

`<pipelineId>` is the pipeline ID to stop (e.g. `pipe_...`).

## Steps

Execute the cancel CLI via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`):

```sh
node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" cancel <pipelineId> [--task <taskId>] --reason "<text>"
```

Request an intentional stop with `cancel <pipelineId> [--task <taskId>] --reason "<text>"` (reason required, 1–200 characters). Without `--task`, stop the whole pipeline; with it, stop that task and fail its dependents while unrelated tasks continue. The CLI writes an atomic request and never kills processes itself; the runner consumes it, stops the worker tree without relay, and records the operator and reason. The receipt confirms the request, not completion: check pipeline status and task logs to verify the stop. Dashboard kill remains a separate action that aborts only the current attempt and relays.

Verify the stop by running `/santa-status` (`node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" status`) and checking task logs, then report the result concisely.

---
description: ⛔ Stop a pipeline or one task with a recorded operator reason
allowed-tools: Bash(node:*)
argument-hint: <pipelineId> [--task <taskId>] --reason "<text>"
---

!`node "${CLAUDE_PLUGIN_ROOT}/dist/index.js" cancel $ARGUMENTS`

Request an intentional stop with `cancel <pipelineId> [--task <taskId>] --reason "<text>"` (reason required, 1–200 characters). Without `--task`, stop the whole pipeline; with it, stop that task and fail its dependents while unrelated tasks continue. The CLI writes an atomic request and never kills processes itself; the runner consumes it, stops the worker tree without relay, and records the operator and reason. The receipt confirms the request, not completion: check pipeline status and task logs to verify the stop. Dashboard kill remains a separate action that aborts only the current attempt and relays.

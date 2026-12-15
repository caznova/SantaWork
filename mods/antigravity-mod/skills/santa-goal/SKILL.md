---
name: santa-goal
description: >-
  🎯 Create, inspect, and update a structured SantaClaude Project Goal (milestones DAG, 0% → 100% progress gate, and Goal Auto-Continue Watchdog).
  Use when the user runs `/santa-goal`, `/santa goal` or starts multi-milestone unattended project work that must continue automatically after each child swarm finishes.
---

# SantaClaude Project Goal (`/santa-goal`)

Track multi-milestone project work in SantaClaude's Goal Ledger so every child swarm completion automatically injects the full project progress snapshot (`done`, `in_progress`, `next unblocked`, `%`) and the **Goal Auto-Continue Watchdog** keeps the owner Boss session progressing to **100%** even when the human is away (and without needing an Agent Mail thread).

## Steps

Run `goal` via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`):

```sh
node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" goal <create|list|status|update|milestone|add-milestone|delete-milestone|link-pipeline|complete|reopen|block|pause|resume|cancel|delete|reassign|auto-continue|nudge> [args...]
```

### Common operations
- **Create a detailed goal with milestone DAG** (include concrete `acceptance`, optional `scope`, `verify_cmd`, `weight`, `target_host`):
  ```sh
  node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" goal create --title "Ship v2 release" --description "Full scope & invariants" --milestones '[{"id":"M1","title":"Backend API","acceptance":"pytest tests/test_api.py 100% pass","scope":["dashboard/"],"verify_cmd":"pytest tests/test_api.py","weight":2},{"id":"M2a","title":"Dashboard UI","depends_on":["M1"],"acceptance":"UI renders and updates live"},{"id":"M2b","title":"CLI client","depends_on":["M1"],"acceptance":"node --test tests/cli.test.js pass"},{"id":"M3","title":"Independent review","kind":"review","depends_on":["M2a","M2b"],"acceptance":"0 must-fix findings"}]' --require-review
  ```
- **Check current session/project goal progress:** `node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" goal status` (or `goal list`; pass `--host "http://<peer-host>:19898"` to inspect/update a peer's goals)
- **Link Swarm pipelines automatically:** pass `--goal <goalId> --milestone <M#>` to `run <spec.json>` (or `"goalId"`/`"milestoneId"` in spec JSON) so milestones auto-transition to `in_progress` and record pipeline IDs.
- **Mark milestone progress & link evidence/pipeline:**
  ```sh
  node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" goal milestone <goalId> <M#> --status in_progress --pipeline <pipelineId>
  node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" goal milestone <goalId> <M#> --status done --evidence "commit <sha>, 42 passed"
  ```
- **Refine goal/milestones mid-flight:** `goal update <goalId> --title ... --description ...`, `goal milestone <goalId> <M#> --depends M1,M2 --kind work --scope a.py,b.py --verify-cmd "..." --weight 2`, `goal add-milestone ...`, `goal delete-milestone <goalId> <M#>`
- **Close at 100% / Reopen / Reassign / Cleanup:** `goal complete <goalId>`, `goal reopen <goalId>`, `goal reassign <goalId> --session <sid>`, `goal auto-continue <goalId> --on|--off`, `goal pause|resume|cancel|delete <goalId>`, `goal block <goalId> --reason "<exact blocker>"`

### Parallel Execution & Resource Isolation
- Prefer parallel dispatch: launch ALL unblocked milestones/tasks at once whenever possible — as concurrent tasks in one Swarm pipeline with non-overlapping `scope`, or as concurrent pipelines (e.g. M2a and M2b above run together after M1).
- Run concurrently when tasks do not contend on files or runtime resources (ports, DBs, containers, simulators/emulators, locks, shared endpoints).
- When tasks would contend on a shared resource, spin up isolated per-task test resources (ephemeral port, separate SQLite file/DB schema, dedicated temp dir, per-task container/volume, or dedicated simulator/emulator instance) so they still run in parallel, and remove those test resources during post-task cleanup.
- Serialize only truly exclusive resources that cannot be cloned or isolated.

### Auto-Continue Watchdog & Safety
- Whenever a child swarm pipeline finishes, the watcher injects `[Project Goal Progress: ...]` with remaining unblocked milestones into the Boss wake prompt.
- If the owner Dashboard Chat Boss goes idle past `grace_seconds` (default 90s) with no running pipeline, no queued wake, and without being stopped by the user, the Goal Auto-Continue Watchdog nudges it automatically.
- Any milestone update, new pipeline, or human message resets the consecutive nudge counter; hitting `max_nudges` (default 5) without progress trips the circuit breaker (`status: blocked`) to prevent runaway loops.

Watch live progress and pause/resume/wake controls in [Mission Control](sidecar://santaclaude/mission_control/) (`http://127.0.0.1:19898`).

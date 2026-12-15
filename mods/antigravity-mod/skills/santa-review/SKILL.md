---
name: santa-review
description: >-
  📬 Inspect, approve, or reject held memory and skill proposals in the SantaClaude Knowledge Gate queue.
  Use when the user runs `/santa-review`, `/santa review` or asks to review the SantaClaude Knowledge Gate.
---

# SantaClaude Knowledge Gate Review (`/santa-review`)

List pending proposals held by the Knowledge Gate, or approve/reject a specific proposal (`kp_<16 hex chars>`) when instructed by the user.

## Arguments

`[approve|reject <kp_id> [reason]]`

## Steps

Run `review` via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`):

```sh
node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" review [approve|reject <kp_id> [reason]]
```

Show the result above to the user. If it is the queue listing, summarise each memory in one short line (what it says, why it was held), and each skill by ID, new/update, companion count, held path, and reason; suggest which to approve or reject. Do not approve or reject anything yourself.

Only execute `approve` or `reject` on explicit user confirmation, then report the outcome concisely.

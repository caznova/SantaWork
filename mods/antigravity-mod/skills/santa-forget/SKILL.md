---
name: santa-forget
description: >-
  🗑️ Hard-delete one or more memories from SantaClaude Worker-Memory (requires admin key).
  Use when the user runs `/santa-forget`, `/santa forget` to purge obsolete memories.
---

# SantaClaude Forget Memory (`/santa-forget`)

Hard-delete obsolete or superseded memory entries from SantaClaude Worker-Memory using the admin token.

## Arguments

`<mem_id> [mem_id...]` (each matching `mem_<16 hex chars>`)

## Steps

Run the `forget` command via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`):

```sh
node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" forget <mem_id> [mem_id...]
```

Report the result above to the user in one short line.

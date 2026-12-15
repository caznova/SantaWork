---
name: santa-rotate
description: >-
  🔄 Skip the next model in SantaClaude's round-robin `fast` pool.
  Use when the user runs `/santa-rotate`, `/santa rotate` or asks to skip the next swarm model.
---

# SantaClaude Rotate Fast Pool (`/santa-rotate`)

Advance the round-robin cursor in the `fast` model pool to skip the next model.

## Arguments

`[fast]` (optional, defaults to `fast`)

## Steps

Run `rotate` via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`):

```sh
node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" rotate [fast]
```

Report the result above in one line. Only **fast** has a turn order to skip: **pinned** draws randomly from each job card (skipping recently failed models), so there is nothing to rotate (see `/santa-pool`).

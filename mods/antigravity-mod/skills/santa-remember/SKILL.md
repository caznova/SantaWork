---
name: santa-remember
description: >-
  🧠 Save a durable fact, preference, or decision to SantaClaude Worker-Memory with Knowledge Gate screening and optional superseding.
  Use when the user runs `/santa-remember`, `/santa remember` or asks to persist a memory in SantaClaude.
---

# SantaClaude Remember (`/santa-remember`)

Save a curated fact, preference, or decision into SantaClaude Worker-Memory.

## Arguments

`[--important] [--kind fact|preference|decision] [--supersedes <mem_id>[,<mem_id>...]] <text>`

Use `--kind decision` only for explicit human input or responses from the operator (policies, approvals, non-goals, or workflow/ops choices). Never save `kind=decision` for coding work, implementation details, or decisions already reflected in code.

## Steps

Run `remember` via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`) using full quoted arguments (no shell variable expansion, backticks, or `$(...)` inside `<text>`):

```sh
node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" remember [--important] [--kind fact|preference|decision] [--supersedes <mem_id,...>] "<text>"
```

`--supersedes` accepts old memory ids (repeat the flag or use commas). Old ids are forgotten only after the replacement is approved and indexed; pending proposals are tracked locally for `review approve`. If indexing is pending, reconcile, verify recall, then run the printed `forget` command. A rejected review keeps the old ids. Tracking lives under `~/.santawork/pending-supersedes/<kp>.json`, so review from another HOME requires manual cleanup. Failed deletes retain that record; once the proposal leaves the queue, use the printed manual `forget` command rather than retrying approval.

Report the result above concisely, including any conflict warnings or manual follow-up. Run knowledge-supersede in the same turn: this flag does not update skills or prove that all conflicting facts were found.

Include held proposal IDs (`/santa-review`). For knowledge-supersede, use `node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" scan --pattern '<old-regex>' --query '<old phrasing>'`.

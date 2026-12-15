---
description: 🧠 Save a fact/preference/decision to SantaClaude Worker-Memory
argument-hint: '[--important] [--kind fact|preference|decision] [--supersedes <mem_id>[,<mem_id>...]] <text>'
allowed-tools: Bash(node:*)
---

Use `--kind decision` only for explicit human input or responses from the operator (policies, approvals, non-goals, or workflow/ops choices). Never save `kind=decision` for coding work, implementation details, or decisions already reflected in code.

!`node "${CLAUDE_PLUGIN_ROOT}/dist/index.js" remember $ARGUMENTS`

`--supersedes` accepts old memory ids (repeat the flag or use commas). Old ids are forgotten only after the replacement is approved and indexed; pending proposals are tracked locally for `review approve`. If indexing is pending, reconcile, verify recall, then run the printed `forget` command. A rejected review keeps the old ids. Tracking lives under `~/.santawork/pending-supersedes/<kp>.json`, so review from another HOME requires manual cleanup. Failed deletes retain that record; once the proposal leaves the queue, use the printed manual `forget` command rather than retrying approval.

Report the result above concisely, including any conflict warnings or manual follow-up. Run knowledge-supersede in the same turn: this flag does not update skills or prove that all conflicting facts were found.

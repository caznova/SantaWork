---
name: santa-diff
description: >-
  🔍 Pre-merge diff inspector for reviewing uncommitted working-tree changes before committing or merging.
  Use when the user runs `/santa-diff`, `/santa diff` or asks for a SantaClaude pre-merge diff check.
---

# SantaClaude Pre-Merge Diff Inspector (`/santa-diff`)

Inspect the current working tree and condensed `HEAD` diff before committing or merging.

## Steps

Collect working-tree status and condensed diff via `run_command`:

```sh
git status --short | head -40 && echo "=== STAT ===" && git diff HEAD --stat | tail -20 && echo "=== DIFF ===" && git diff HEAD -U1 | head -200
```

Review the diff above for bugs, leftover debug code, or secrets. Report findings, then ask whether to commit.

Include unintended behavioral changes, temporary scaffolding, hardcoded tokens and `.env` leaks in the review.

---
description: 🔍 Pre-merge diff inspector
allowed-tools: Bash(git diff:*), Bash(git status:*)
---

Working tree:

!`git status --short | head -40`

Diff (HEAD, condensed):

!`git diff HEAD --stat | tail -20`
!`git diff HEAD -U1 | head -200`

Review the diff above for bugs, leftover debug code, or secrets. Report findings, then ask whether to commit.

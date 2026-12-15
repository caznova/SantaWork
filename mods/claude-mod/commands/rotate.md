---
description: 🔄 Skip the next model in the fast pool
allowed-tools: Bash(node:*)
argument-hint: '[fast]'
---

!`node "${CLAUDE_PLUGIN_ROOT}/dist/index.js" rotate $ARGUMENTS`

Report the result above in one line. Only **fast** has a turn order to skip: **pinned** draws randomly from each job card (skipping recently failed models), so there is nothing to rotate (see `/santaclaude:pool`).

---
description: 📬 Review what the Knowledge Gate held for you (approve / reject)
argument-hint: '[approve|reject <kp_id> [reason]]'
allowed-tools: Bash(node:*)
---

!`node "${CLAUDE_PLUGIN_ROOT}/dist/index.js" review $ARGUMENTS`

Show the result above to the user. If it is the queue listing, summarise each memory in one short line (what it says, why it was held), and each skill by ID, new/update, companion count, held path, and reason; suggest which to approve or reject. Do not approve or reject anything yourself.

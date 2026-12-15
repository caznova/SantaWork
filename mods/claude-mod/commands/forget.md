---
description: 🗑️ Delete memories from SantaClaude Worker-Memory (admin key)
argument-hint: <mem_id> [mem_id...]
allowed-tools: Bash(node:*)
---

!`node "${CLAUDE_PLUGIN_ROOT}/dist/index.js" forget $ARGUMENTS`

Report the result above to the user in one short line.

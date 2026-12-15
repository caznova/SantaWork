---
description: 📥 Sync discovered skills to central resolver
allowed-tools: Bash(node:*)
---

!`node "${CLAUDE_PLUGIN_ROOT}/dist/index.js" sync`

By default only `~/.santawork/skills/own` and the `:`-separated directories in `SANTAWORK_SKILL_SOURCES` are registered. Set `SANTAWORK_SCAN_HARNESS_SKILLS=1` to also register each harness's `runtime.skillRoots` from `templates/harnesses.json` plus `SANTACLAUDE_SKILL_SOURCES`. To preview without writing anything, run `node "${CLAUDE_PLUGIN_ROOT}/dist/index.js" sync --dry-run`.

Report the sync result above (one line).

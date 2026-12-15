---
name: santa-sync
description: >-
  📥 Sync discovered skills (by default `~/.santawork/skills/own`) to the SantaClaude Central Skill Resolver.
  Use when the user runs `/santa-sync`, `/santa sync` or asks to synchronize SantaClaude skills.
---

# SantaClaude Skill Sync (`/santa-sync`)

Push newly created or modified `SKILL.md` folders (including companion files) from Antigravity and other local skill sources to the SantaClaude Central Skill Resolver with Knowledge Gate screening.

## Steps

Preview first when unsure what would be pushed, Knowledge-Gate-screened or pruned. Run `sync` via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`):

```sh
node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" sync
```

By default only `~/.santawork/skills/own` and the `:`-separated directories in `SANTAWORK_SKILL_SOURCES` are registered. Set `SANTAWORK_SCAN_HARNESS_SKILLS=1` to also register each harness's `runtime.skillRoots` from `templates/harnesses.json` plus `SANTACLAUDE_SKILL_SOURCES`. To preview without writing anything, run `node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" sync --dry-run`.

Report the sync result above (one line).

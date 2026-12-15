---
name: santa-index
description: >-
  🗂️ Provision and activate the SantaClaude Code Index LaunchAgent watcher for the current project.
  Use when the user runs `/santa-index`, `/santa index` or asks to set up the SantaClaude code-index watcher.
---

# SantaClaude Code Index Provisioner (`/santa-index`)

Auto-provision and start the background Code Index sync watcher daemon (`launchd`) for the active Git repository.

## Steps

Run the `index` command in the workspace root via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`):

```sh
node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" index
```

Report the result above (one line).

---
name: santa-ui
description: >-
  🖥️ Open the SantaClaude Mission Control Dashboard (`http://127.0.0.1:19898`) and surface the Mission Control UI shortcut.
  Use when the user runs `/santa-ui`, `/santa ui` or asks to open Mission Control.
---

# SantaClaude Mission Control UI (`/santa-ui`)

Open the SantaClaude Mission Control & Observability Dashboard (`http://127.0.0.1:19898`) and offer the one-click Mission Control shortcut.

## Steps

1. Ensure the dashboard is awake, then open it via `run_command`:

   ```sh
   curl -fsS --max-time 1 http://127.0.0.1:19898/api/status >/dev/null 2>&1 || nohup python3 "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/dashboard/server.py" >/dev/null 2>&1 &
   open http://127.0.0.1:19898 && echo opened
   ```

2. Tell the user (in one short line) that Mission Control was opened at `http://127.0.0.1:19898`, and include the Mission Control link on its own line so they can also toggle Mission Control + the Boss/Swarm status band right inside Antigravity's side pane:

   [Mission Control](sidecar://santaclaude/mission_control/) (`http://127.0.0.1:19898`)

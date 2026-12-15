# SantaWork for Pi (`pi-mod`)

> 🌐 **Language:** **English** | [ภาษาไทย](../../docs/th/mods/pi-mod.md)

Pi appears in SantaWork in **two separate roles** — do not confuse them:

1. **Pi as a Boss harness (`mods/pi-mod`, this document).** The interactive `pi`
   CLI (including `pi --mode rpc`) becomes a first-class SantaWork Boss harness, like
   Claude Code, Antigravity, Codex, and ZCode: Smart Boss policy, 14 `/santa-*` commands,
   Mission Control (`http://127.0.0.1:19898`), built-in CPU Central Services (Worker-Memory,
   Knowledge Gate, Skill-Resolver, Code-Index), and Agent Mail across **SantaWork Network (`#/network`)**.
2. **Pi as a Swarm worker CLI backend (`engine_policy.default_cli: "pi"`).** SantaWork supports ONLY
   **`pi`** and **`maki`** (default `maki`) as backend worker CLI harnesses for Custom Providers
   (with editable `Pi` & `Maki` binary paths `engine_policy.cli_paths` in **Models → Pool `#/pool`**,
   and providers/proxies configured in `#/providers` and `#/proxies`). When `pi` is selected, the
   DAG runner spawns headless `pi` workers with a generated `models.json`, scoped MCP, and
   `piWorkerExtension.js`. That worker path is documented in [`../../docs/backends.md`](../../docs/backends.md),
   not here.

Build Core first from the repository root: `npm --prefix mods/claude-mod run build`.
The generated rules include `verificationDiscipline` from `templates/boss-policy.json` (run each
applicable check once per revision by default) and respect `response_language` in
`config/santawork.json` (configurable in **Settings `#/settings`**, default **`English`**).

## Connection Config (`mod-connection.json`)

`pi-mod` reads `<mod>/config/mod-connection.json` / `santawork.config.json` (or user overrides in
`~/.santawork/mods/pi-mod.json`, `~/.santawork/mod-connection.json`, or
`SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL`) to connect back to local or remote SantaWork
Mission Control (`http://127.0.0.1:19898` by default, LAN IP, or public Tailscale Funnel /
Cloudflare Tunnel URL). Copy the connection URL in 1 click from **Settings (`#/settings`)** or the
macOS app toolbar, or pass `--url <url> --token <tok>` to `install-plugin.sh`.

## Components & event lifecycle

Everything below is implemented in
[`extensions/santaclaude/index.js`](./extensions/santaclaude/index.js), a Pi extension
(`module.exports = function santaPiExtension(pi)`):

- **14 `/santa-*` commands + `/skill:santa-*` skills.** The extension registers
  `santa-<cmd>` for all 14 command IDs (`cancel`, `diff`, `forget`, `goal`, `index`, `msg`, `pool`,
  `remember`, `review`, `rotate`, `run`, `status`, `sync`, `ui`) via `pi.registerCommand`;
  each handler routes to the matching `/skill:santa-<cmd>` (via `pi.sendUserMessage`, with
  `deliverAs: 'followUp'` when a turn is still running). The skill text comes from
  `skills/santa-<cmd>/SKILL.md` (rendered from `templates/`).
- **`config/mod-connection.json` / [`santawork.config.json`](./santawork.config.json)** — default
  Mission Control connection settings (`http://127.0.0.1:19898`).
- **[`AGENTS.md`](./AGENTS.md)** — generated rules file (Smart Boss policy + command index),
  installed into `${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}/AGENTS.md` inside
  `SANTACLAUDE:START`/`SANTACLAUDE:END` markers. The extension itself appends the Smart Boss
  policy to the system prompt when enabled and not already present in the incoming prompt.
- **Six Pi events:**
  - `session_start` — sets `PI_SESSION_ID`/`CLAUDE_CODE_SESSION_ID`, cold-starts Mission
    Control (`dashboard/server.py` on `:19898`) if local and unreachable, registers the project
    folder with SantaWork's built-in in-process CPU Code-Index watcher (`scripts/ensure-project-watcher.py`
    — zero `launchd` `.plist` daemons, unless `SANTA_NO_SPAWN_DAEMONS=1`), registers the session,
    and shows `🎅 SantaWork #<n>` / status band via `ctx.ui.setStatus` when a UI is present. Central
    Skills starts completely clean (`0` skills, `0` inject stats) with no automatic background push
    of host skills; syncing is strictly opt-in via `/santa-sync` or **Brain → Skills (`#/skills`)**
    (which also offers **Clear Inject Stats** and **Clear Central Skills**).
  - `input` — attests human-typed `/santa-remember` requests to the Knowledge Gate
    (`human_typed`); always returns `{ action: 'continue' }`.
  - `before_agent_start` — spools the prompt lifecycle record to `~/.santawork/agent-bus/spool.jsonl`,
    claims Agent Mail verbatim, adds `[SantaClaude Project Paths: plans_dir=...; santa_cli=...]`
    on the first project turn, builds prompt context (git state, memory policy, JIT skill +
    Worker-Memory recall, 4.5 s cap), and appends the Smart Boss policy to
    `event.systemPrompt` if its marker is absent and policy is enabled.
  - `tool_call` — injects `CLAUDE_CODE_SESSION_ID` into matching SantaWork CLI calls in `bash`,
    publishes `PreToolUse` telemetry (redacted) to Mission Control, and runs the Smart Boss fan-out
    guard (below).
  - `tool_execution_end` — publishes `PostToolUse` telemetry and sends bash attestations to the
    Knowledge Gate.
  - `agent_settled` — Pi's end-of-agent-turn event: runs opt-in `skill-sync` (for
    `~/.santawork/skills/own` and explicit `SANTAWORK_SKILL_SOURCES`) and appends a v2 `Stop`
    lifecycle record through [`../claude-mod/hooks/hook-spool.sh`](../claude-mod/hooks/hook-spool.sh).
- **Smart Boss fan-out guard** — in project boss sessions, `tool_call` blocks
  **`subagent`, `Agent`, `Task`, `Workflow`, `spawn_agent`** and directs the model to submit a
  SantaWork DAG plan via `/santa-run` (routing tasks across `fast` and `pinned` pools).
  Bypasses: free sessions (outside `~/projects`), `~/.santawork/boss-mode-off`, and swarm
  workers — the whole extension returns early when `SANTA_SWARM=1` is set.
- **RPC-compatible `ctx.ui.setStatus`** — status updates are guarded by `ctx?.hasUI` and use
  the RPC `setStatus` request (`statusKey: 'santaclaude'`), so RPC clients show the same status
  band as the terminal UI.

With `SANTA_DASHBOARD_CHAT=1`, startup registers the session but skips daemon launch, skill sync,
and the status badge. `agent_settled` skips the detached sync and `Stop` record in this mode.

## Prerequisites

- A SantaWork checkout (`SANTAWORK_ROOT`) with **`mods/claude-mod/dist` built** (the extension loads
  Core from there; `SANTA_CLAUDE_MOD_DIST` overrides the location).
- `pi` installed. `PI_CODING_AGENT_DIR` selects the agent directory (default `~/.pi/agent`).

## Install

From the repository root:

```sh
./mods/pi-mod/scripts/install-plugin.sh
# Optional remote/LAN server connection:
# ./mods/pi-mod/scripts/install-plugin.sh --url https://your-tunnel.example --token <tok>
```

The installer symlinks `extensions/santaclaude/` and the 14 `skills/santa-*` folders into
`${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}` (refusing to replace real directories; replacements
are staged and published atomically) and updates only the `SANTACLAUDE:START` /
`SANTACLAUDE:END` block in the agent dir's `AGENTS.md`. It does not change your model or
provider settings. Restart `pi` afterwards and type `/santa-status` to see Mission Control, or
`/santa-run` to dispatch a plan. Keep the checkout in place; rerun the installer after moving
it or updating the rules.

## Pi RPC mode (`pi --mode rpc`)

Pi RPC clients use the same installation through `pi --mode rpc`. Restart the Pi process to pick up
the commands: `/santa-*` entries appear in RPC `get_commands` alongside `/skill:santa-*`, and
session status uses the RPC-compatible `setStatus` request. No separate plugin is required.

## Regenerate & Check

The rules file and skills are rendered from `templates/` — do not hand-edit the generated
Markdown:

```sh
node scripts/render-harness.cjs --harness pi --out mods/pi-mod
node scripts/render-harness.cjs --harness pi --out mods/pi-mod --check
```

## Verify

```sh
node ./mods/pi-mod/test/test_adapter.cjs
```

The test drives the real extension with a stub `pi` API (commands, all six events, Agent Mail,
fan-out guard, and the `pi --mode rpc` `setStatus`/`get_commands` shapes) against a temporary
`SANTAWORK_HOME` and real compiled Core.

## Uninstall

Remove the `extensions/santaclaude` and `skills/santa-*` symlinks from
`${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}` and delete the `SANTACLAUDE:START` /
`SANTACLAUDE:END` block from its `AGENTS.md`.

## Documentation

[`../README.md`](../README.md) (mods hub) · [`../../README.md`](../../README.md) ·
[`../../docs/modes.md`](../../docs/modes.md) · [`../../docs/backends.md`](../../docs/backends.md)

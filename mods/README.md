# SantaWork Harness Mods (`mods/`)

> 🌐 **Language:** **English** | [ภาษาไทย](../docs/th/mods.md)

Every AI harness SantaWork supports lives under `mods/` — five mods, one shared Core, one policy
source. Each mod is the native plugin/adapter for its harness; all of them reuse the same
compiled Core (`mods/claude-mod/dist`) and the same generated policy text from `templates/`
(Single Source of Truth — never fork per-harness prose; edit `templates/` and re-render with
`scripts/render-harness.cjs`).

## Architecture overview

- **[`mods/claude-mod`](claude-mod/README.md) — Core Runtime & Supervisor (and the Claude Code Boss plugin).**
  It plays two roles at once:
  1. **SantaWork Core Runtime & Supervisor shared by all 5 mods and Mission Control (`http://127.0.0.1:19898`)** —
     the CLI (`dist/index.js`), the DAG runner (`src/supervisor/dagRunner.ts`), worker CLI dispatch
     (`src/supervisor/cliBackends.ts` — backend harnesses **`pi`** and **`maki`**, plus native
     subscription CLIs `agy`, `muse`, and `claude`), and the Central Services bridge
     (`src/services/bridgeClient.ts` — Worker-Memory, Knowledge Gate, Skill-Resolver, and
     Code-Index). Every adapter calls into this build; Mission Control talks to the same runtime.
  2. **The native Claude Code Desktop & CLI Boss plugin** — 14 `/santaclaude:*` commands, 8 lifecycle
     hook events, the role-band UI module, and the plugin manifest.
- **[`mods/antigravity-mod`](antigravity-mod/README.md), [`mods/codex-mod`](codex-mod/README.md),
  [`mods/pi-mod`](pi-mod/README.md), [`mods/zcode-mod`](zcode-mod/README.md) — native harness
  adapters reusing Core.** Each one translates its harness's lifecycle hooks/extension events to
  the Core modules and CLI without modifying a single byte of Core. They add only the harness
  surface: hook payloads, tool-name mapping, rules file, 14 skills, connection config, and install script.

### Pools, Providers, Backend Harnesses & Jev

- **Boss vs. Worker separation**: `claude-mod` (or any other Boss mod) only integrates your interactive
  Boss session — it does **not** force swarm workers onto that CLI.
- **Swarm routing pools (`config/santawork.json`, default template `config/santawork-default.json`)**:
  - **`fast`** — round-robin pool defaulting to `agy`, `muse`, and `claude` subscription models.
  - **`pinned`** — job-card pool defaulting to `general` (**`Default Pinned`** is configured in **Runs → Agents & Mail (`#/agents`)**).
  - There is no `normal` pool and zero `9router` dependency.
- **Worker CLI dispatch (`engine_policy.default_cli`)**:
  - **Backend worker CLI harnesses**: ONLY **`pi`** and **`maki`** (default `maki`), with editable `Pi` and `Maki` binary paths (`engine_policy.cli_paths`) in **Models → Pool (`#/pool`)**. Custom Providers configured in **Models → Providers (`#/providers`)** and routed via **Settings → Proxy Pool (`#/proxies`)** run on the selected `pi` or `maki` harness.
  - **Native subscription CLIs**: pool entries for `agy`, `muse`, and `claude` run on their own signed-in subscription CLIs.
  - **Jev Auto-Picker**: configurable in **Settings (`#/settings`, `/api/jev`)**, defaulting to **`OpenCode Free — jev-1.13-free`** (`https://opencode.ai/zen/v1/systemone`).
  - **Human Response Language**: configurable in **Settings (`#/settings`)** (`response_language`, default **`English`**; prompts no longer hardcode Thai responses).

See [worker routing](../docs/backends.md) and [modes & pools](../docs/modes.md) for full details.

## Per-mod connection config (`mod-connection.json` & `mod-config`)

Every mod (`antigravity-mod`, `claude-mod`, `codex-mod`, `pi-mod`, `zcode-mod`) reads its connection configuration to reach local or remote SantaWork Mission Control (`http://127.0.0.1:19898` by default, a LAN IP, or a public **Tailscale Funnel** / **Cloudflare Tunnel** URL). You can copy the connection URL or CLI install snippet in 1 click from **Settings (`#/settings`)** or the **macOS app toolbar**.

From the repository root, build the shared Core before inspecting or updating connections via CLI:

```sh
(cd mods/claude-mod && npm ci && npm run build)
node mods/claude-mod/dist/index.js mod-config
node mods/claude-mod/dist/index.js mod-config --mod all
```

Connection settings resolve in highest-precedence order:

1. **Environment variables**: `SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL` (or `SANTAWORK_PORT=19898`) and `SANTAWORK_AUTH_TOKEN`.
2. **User state files (`~/.santawork/`)**: per-mod `~/.santawork/mods/<mod>.json` or shared `~/.santawork/mod-connection.json` (`~/.santawork/mod-config.json`).
3. **Mod bundle config**: `<mod>/config/mod-connection.json` / `mods/<mod>/santawork.config.json` (`server_url`, `auth_token`, `enabled`), defaulting to `http://127.0.0.1:19898`.

To configure a mod during installation, pass `--url <url> --token <tok>` to `./mods/<mod>/scripts/install-plugin.sh`. To update a mod independently of installation, run:

```sh
node mods/claude-mod/dist/index.js mod-config --mod claude-mod --url <url> --token <tok>
```

Use HTTPS for remote tunnels and keep access tokens out of checked-in files.

The connected SantaWork server runs [Central Services](../services/README.md) built-in and in-process on CPU (`dashboard/central/`, stored under `~/.santawork/central/*.db`): Worker-Memory + Knowledge Gate, Skill-Resolver, Code-Index + folder watcher, and Memory Reorganizer — with zero `launchd` `.plist` daemons and zero Telegram dependencies. Peers in **SantaWork Network (`#/network`, `/api/network/*`)** automatically forward Central Service requests to the elected Master; no per-mod service installation is required.

**Clean Central Skills by default**: Central Skills starts completely clean (`0` skills, `0` inject stats) with no automatic background push of host skills. Syncing skills is strictly opt-in via `/santa-sync` (or `/santaclaude:sync` / `$santa-sync`) or **Brain → Skills (`#/skills`)**, which also provides **Clear Inject Stats** and **Clear Central Skills**.

## Comparison matrix

| | Claude Code | Antigravity | Codex | Pi | ZCode |
|---|---|---|---|---|---|
| **Mod directory** | [`mods/claude-mod`](claude-mod/README.md) | [`mods/antigravity-mod`](antigravity-mod/README.md) | [`mods/codex-mod`](codex-mod/README.md) | [`mods/pi-mod`](pi-mod/README.md) | [`mods/zcode-mod`](zcode-mod/README.md) |
| **Target harness / client** | Claude Code Desktop & CLI | Google Antigravity | Codex CLI | Pi CLI (`pi` and `pi --mode rpc`) | ZCode 0.17.1 |
| **Slash prefix** | `/santaclaude:` | `/santa-` | `$santa-` | `/santa-` (also `/skill:santa-*`) | `/santa-` |
| **Skills / commands (14)** | `commands/*.md` → `/santaclaude:<cmd>` | `skills/santa-<cmd>/SKILL.md` | `skills/santa-<cmd>/SKILL.md` | `skills/santa-<cmd>/SKILL.md` + registered `/santa-<cmd>` commands | `skills/santa-<cmd>/SKILL.md` |
| **Lifecycle integration** | Plugin hooks — 8 events in `hooks/hooks.json` (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `Notification`, `SessionEnd`, `SubagentStop`) | Hooks — 5 camelCase events (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop`) via `hooks/adapter.cjs` | Hooks — 5 events (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`) merged from `hooks/hooks.template.json` into `$CODEX_HOME/hooks.json` | Pi extension — 6 events in `extensions/santaclaude/index.js` (`session_start`, `input`, `before_agent_start`, `tool_call`, `tool_execution_end`, `agent_settled`) | Hooks — 7 registered in `hooks/hooks.json`; 5 active in 0.17.1 (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`) |
| **UI integration** | `hooks/role-band.tsx` + generated `hooks/roleBandState.ts` | Antigravity Sidecar (`sidecars/mission_control/`, generated `roleBandState.mjs`) | Mission Control `:19898` | Pi `setStatus` (RPC-compatible) + Mission Control `:19898` | Mission Control `:19898` |
| **Rules file** | `CLAUDE.md` (policy rendered by `scripts/boss_policy.py --render-prompt`) | `rules/AGENTS.md` | `AGENTS.md` | `AGENTS.md` | `rules/AGENTS.md` |
| **Install command** | `claude --plugin-dir ~/projects/SantaWork/mods/claude-mod` | `sh ./mods/antigravity-mod/scripts/install-plugin.sh` | `./mods/codex-mod/scripts/install-plugin.sh` | `./mods/pi-mod/scripts/install-plugin.sh` | `./mods/zcode-mod/scripts/install-plugin.sh` |
| **Verify command** | `node mods/claude-mod/dist/test/test_santaclaude.js` | `node ./mods/antigravity-mod/test/test_adapter.cjs` | `node ./mods/codex-mod/test/test_adapter.cjs` | `node ./mods/pi-mod/test/test_adapter.cjs` | `node ./mods/zcode-mod/test/test_adapter.cjs` |

All 14 command IDs are identical across every mod: `cancel`, `diff`, `forget`, `goal`, `index`,
`msg`, `pool`, `remember`, `review`, `rotate`, `run`, `status`, `sync`, `ui`. Only the prefix and
packaging change (native command file vs. skill folder).

## SSOT Template Workflow

Shared policy, commands, skills, and role-band state are rendered from `templates/` — add a harness by adding a profile
to `templates/harnesses.json`, never by forking per-harness text:

| Template | Role |
|---|---|
| `templates/harnesses.json` | Harness profiles (tools, slash/skill prefixes, rules path, session env vars, blocked fan-out, launch/wait instructions) |
| `templates/boss-policy.json` | Canonical Smart Boss Mode policy (including `verificationDiscipline`: run each applicable check once per revision by default; sections + free-session/no-project paragraphs; language dynamically follows `response_language` in `config/santawork.json`, default `English`) |
| `templates/skills/*.md.tmpl` | 14 actions — Claude frontmatter and Pi menu descriptions, then `{{command}}`, `{{skill}}`, and `{{shared}}` sections |
| `templates/roleBandState.mjs` | Standalone role-band logic for Claude and Antigravity |

Rendering and checking:

```sh
node scripts/render-harness.cjs                 # render all checked-in bundles into mods/*
node scripts/render-harness.cjs --harness claude --out mods/claude-mod --check   # byte-for-byte
node scripts/render-harness.cjs --check         # verify all 5 bundles; exit 0 = in sync
```

`--check` compares every generated file byte-for-byte and rejects unexpected extra files
(except each harness's known runtime files — hooks, installers, tests, sidecar sources).
`scripts/boss_policy.py` is the Python twin of the policy renderer (used by Dashboard
Chat); parity is asserted by `tests/harness_templates.test.js`. Never hand-edit rendered
Markdown (commands, skills, rules files, `roleBandState.*`) — edit `templates/` and re-render.

## Shared settings

| Variable / Path | Meaning |
|---|---|
| `SANTAWORK_ROOT` | Repository root override. Core (`resolveSantaRoot`) and every adapter resolve the checkout through it; default is the checkout containing the running code (`~/projects/SantaWork`). |
| `SANTAWORK_HOME` | Runtime state home override (defaults to `~/.santawork/`, storing `central/*.db`, `mods/*.json`, `runs/`, `sessions/`, etc.). |
| `SANTAWORK_PORT` | Mission Control server port (default `19898`, `http://127.0.0.1:19898`) — used by the server, hooks, adapters, and worker telemetry. |
| `SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL` | Explicit Mission Control base URL override for local, LAN, or Tailscale Funnel / Cloudflare Tunnel connections. |
| `SANTAWORK_SKILL_SOURCES` | `:`-separated extra skill roots scanned during opt-in skill sync (`/santa-sync` or `#/skills`). |
| `SANTA_CLAUDE_MOD_ROOT` | Override for the `mods/claude-mod/` directory when the running copy cannot locate it (e.g. plugin caches, symlinks). |
| `SANTA_CLAUDE_MOD_DIST` | Override for the compiled Core (`mods/claude-mod/dist`). |
| `SANTA_SWARM=1` | Set by the DAG runner for headless swarm workers inside task worktrees: identifies workers so Boss policy and Boss-only fan-out guards do not apply. Pi skips its Boss extension entirely. |
| `SANTA_BUS` | `0` disables Agent Bus / Agent Mail publication (spool + mail hints). Otherwise active when `~/.santawork/agent-bus/client.json` exists and is enabled. |
| `~/.santawork/boss-mode-off` | File escape hatch: when it exists, Smart Boss Mode policy and fan-out guards are disabled in every mod. |

## Documentation

| Document | Contents |
|---|---|
| [`../README.md`](../README.md) | System overview, quick start, testing |
| [`../docs/modes.md`](../docs/modes.md) | Swarm routing pools (`fast` / `pinned` and Jev Auto-Picker) + session operation modes |
| [`../docs/backends.md`](../docs/backends.md) | Backend worker CLI harnesses (`pi` / `maki`), Proxy Pool, Custom Providers, and native subscription CLIs (`agy` / `muse` / `claude`) |
| [`../docs/worker-subagents.md`](../docs/worker-subagents.md) | Claude worker subagent scoping |
| [`../docs/agent-bus.md`](../docs/agent-bus.md) | Agent Mail — cross-host letters across SantaWork Network (`#/network`) peers |

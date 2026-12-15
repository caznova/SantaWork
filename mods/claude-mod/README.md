# SantaWork — Claude Code Mod & Core Runtime (`claude-mod`)

> 🌐 **Language:** **English** | [ภาษาไทย](../../docs/th/mods/claude-mod.md)

`claude-mod` plays two roles at once:

1. **SantaWork Core Runtime & Supervisor shared by all 5 mods and Mission Control (`http://127.0.0.1:19898`).**
   The CLI (`dist/index.js`), the DAG runner, the multi-CLI worker backends, and the built-in CPU
   Central Services bridge all compile here. `antigravity-mod`, `codex-mod`, `pi-mod`, and
   `zcode-mod` are thin native adapters that call into this build (`harness/harnessRuntime.js` +
   the CLI) without modifying any Core file.
2. **The native Claude Code Desktop & CLI Boss plugin** — 14 commands, 8 lifecycle hooks, and the
   role-band UI module, packaged with `.claude-plugin/plugin.json`.

## Connection Config (`mod-connection.json` & `mod-config`)

`claude-mod` reads `<mod>/config/mod-connection.json` / `santawork.config.json` (or user overrides in
`~/.santawork/mods/claude-mod.json`, `~/.santawork/mod-connection.json`, or
`SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL` / `SANTAWORK_PORT=19898`) to connect to local or
remote SantaWork Mission Control (`http://127.0.0.1:19898` by default, LAN IP, or public Tailscale
Funnel / Cloudflare Tunnel URL). Users can copy the connection URL in 1 click from **Settings
(`#/settings`)** or the macOS app toolbar, or configure via CLI:

```sh
node mods/claude-mod/dist/index.js mod-config --mod claude-mod --url <url> --token <tok>
```

## Components

- **`.claude-plugin/plugin.json`** — plugin manifest (`santaclaude`). The repository root also
  carries **`.claude-plugin/marketplace.json`** (local marketplace whose `source` is
  `./mods/claude-mod`) for marketplace-based installs.
- **`commands/*.md` — 14 `/santaclaude:*` commands** rendered from `templates/skills/*.md.tmpl`:
  `/santaclaude:cancel`, `/santaclaude:diff`, `/santaclaude:forget`, `/santaclaude:goal`,
  `/santaclaude:index`, `/santaclaude:msg`, `/santaclaude:pool`, `/santaclaude:remember`,
  `/santaclaude:review`, `/santaclaude:rotate`, `/santaclaude:run`, `/santaclaude:status`,
  `/santaclaude:sync`, `/santaclaude:ui`.
- **`hooks/hooks.json` — all 8 hook events** wired to `dist/index.js` and the spool script:
  - `SessionStart` (`startup|resume|clear`) → `session-start`: wakes Mission Control (`:19898`) if
    needed, registers the project folder with the built-in in-process CPU Code-Index watcher
    (`scripts/ensure-project-watcher.py` — zero `launchd` `.plist` daemons), and sets the
    daily-numbered session title. Central Skills starts completely clean (`0` skills, `0` inject
    stats) with no automatic background push of host skills; skill syncing is strictly opt-in via
    `/santaclaude:sync` or **Brain → Skills (`#/skills`)** (which also provides **Clear Inject Stats**
    and **Clear Central Skills**).
  - `UserPromptSubmit` → `prompt-submit lifecycle`: git state, curated-memory policy line,
    JIT skill + Worker-Memory recall, Agent Mail, session title (4.5 s hard cap). Response language
    follows `response_language` in `config/santawork.json` (configurable in `#/settings`, default
    **`English`**).
  - `PreToolUse` / `PostToolUse` → `tool-event pre|post` (async): telemetry to Mission Control
    and Knowledge Gate attestations.
  - `Stop` → asynchronous `skill-sync` (for `~/.santawork/skills/own` and explicit
    `SANTAWORK_SKILL_SOURCES`) and a v2 lifecycle record via `hooks/hook-spool.sh`.
  - `Notification` → v2 lifecycle record via `hooks/hook-spool.sh`.
  - `SessionEnd` → `agent-end` (2 s timeout) + `hook-spool.sh` v2 record.
  - `SubagentStop` → `agent-end` (2 s timeout).
- **`hooks/hook-spool.sh`** — no-network agent-bus fast path: appends v2 lifecycle records to
  `~/.santawork/agent-bus/spool.jsonl` (exits immediately when the bus is disabled or
  `SANTA_BUS=0`).
- **`hooks/role-band.tsx` + generated `hooks/roleBandState.ts`** — Claude Code UI module that
  polls `http://127.0.0.1:19898/api/hierarchy` (or the configured server URL) and renders the live
  `👑 Boss` / `🐝 swarm` role band. `roleBandState.ts` is generated from
  `templates/roleBandState.mjs` by `scripts/render-harness.cjs`.
- **`src/` — the SantaWork Core runtime**:
  - `index.ts` — CLI entrypoint (`dist/index.js`) + hook dispatch (`run`, `wait`, `goal`, `msg`,
    `mod-config`, `status`, `code-index`, `remember`, `review`, `forget`, `scan`, `sync`,
    `skill-sync`, `session-start`, `prompt-submit`, `tool-event`, `agent-end`).
  - `harness/harnessRuntime.ts` — shared runtime used by every adapter: checkout/core/dist path
    resolution (`SANTAWORK_ROOT`, `SANTAWORK_HOME`, `SANTA_CLAUDE_MOD_ROOT`, `SANTA_CLAUDE_MOD_DIST`),
    `SANTAWORK_SKILL_SOURCES`, Mission Control queries, first-turn claiming, redacted event payloads.
  - `services/appConfig.ts` — per-mod connection resolution (`SANTAWORK_DASHBOARD_URL` /
    `SANTAWORK_SERVER_URL` / `SANTAWORK_PORT=19898`, `~/.santawork/mods/<mod>.json`,
    `~/.santawork/mod-connection.json`, and `<mod>/config/mod-connection.json` / `santawork.config.json`).
  - `supervisor/dagRunner.ts` — DAG scheduling, automatic relay failover, liveness watchdog.
  - `supervisor/cliBackends.ts` — worker CLI dispatch (see below).
  - `supervisor/piWorkerExtension.ts` — telemetry + guard extension injected into `pi` workers.
  - `supervisor/makiWorkerPlugin.lua` — Maki tool telemetry, `remember` attestations, and staged-skill allowlist.
  - `supervisor/workerSubagents.ts` — Claude subscription worker subagent scoping hook (see
    [`../../docs/worker-subagents.md`](../../docs/worker-subagents.md)).
  - `supervisor/modelRouter.ts` — **`fast`** and **`pinned`** model pools (no `normal` pool, zero `9router`);
    `supervisor/jevJobPick.ts` — **Jev Auto-Picker** for pinned job cards (configurable in
    `#/settings` via `/api/jev`, defaulting to **`OpenCode Free — jev-1.13-free`** at
    `https://opencode.ai/zen/v1/systemone`, 5 s timeout).
  - `supervisor/supervisorBridge.ts` — instant worktree & script workers;
    `supervisor/cliSlots.ts` — per-CLI concurrency caps;
    `supervisor/mcpSync.ts` — scoped MCP config sync for `agy` / `muse` targets;
    `supervisor/pluginRoot.ts` — plugin-cache delegation (see below).
  - `services/bridgeClient.ts` — client for built-in CPU Central Services (`/api/central/*` on
    `:19898`, stored in `~/.santawork/central/*.db`: Skill-Resolver, Worker-Memory, Knowledge Gate,
    and Code-Index), plus `agentMail.ts`, `goalClient.ts`, and `codeIndex.ts` (routed across
    **SantaWork Network `#/network`**, `/api/network/*`).
  - `skills/` — `autoSkillLearner.ts` (opt-in skill sync), `skillFolder.ts`, `taskSkills.ts`,
    `toolMapping.ts` (per-harness tool-note adaptation).
  - `memory/` — `memoryContext.ts` (swarm env, memory policy lines), `attest.ts`, `scan.ts`,
    `supersede.ts`.
  - `hooks/` — `agentMailHook.ts`, `preMessageHook.ts` (git state), `sessionTitle.ts`.
  - `ui/MissionControl.ts` — UI cards, live stream, diff preview for `:19898`.
- **`native/processOwner.c`** — macOS `KERN_PROCARGS2` process-ownership reader (bounded
  stdout protocol, never prints argv/environments). Built by
  `scripts/build-process-owner.cjs` into `dist/supervisor/process-owner` during `npm run build`
  (other platforms fail closed at runtime).

## Worker CLI Harnesses, Pools & Providers

`claude-mod` is the Boss plugin/mod for Claude Code sessions, whereas swarm worker execution in
`supervisor/cliBackends.ts` separates **Custom Provider backend CLI harnesses** from **native
subscription CLIs** (configured in `config/santawork.json`, default template
`config/santawork-default.json`):

- **Backend worker CLI harnesses (`engine_policy.default_cli`)**: ONLY **`"pi"`** and **`"maki"`**
  (default `"maki"`), with editable `Pi` & `Maki` binary paths (`engine_policy.cli_paths`) in
  **Models → Pool (`#/pool`)** (falling back between `maki` and `pi` if only one binary is installed).
  Custom Providers configured in **Models → Providers (`#/providers`)** and routed via
  **Settings → Proxy Pool (`#/proxies`)** run on the selected `pi` or `maki` harness. For `maki`,
  Core checks `SANTA_MAKI_BIN`, then `engine_policy.cli_paths.maki`, then `PATH`, then
  `~/.local/bin/maki`; each attempt gets an isolated directory under `~/.santawork/maki-workers/`
  (including `mcp.toml` when scoped MCP servers are configured).
- **Native subscription CLIs**: pool entries with `"provider": "agy"`, `"muse"`, or `"claude"` run
  on their respective signed-in native CLIs.
- **Pools**: **`fast`** (defaults to `agy`, `muse`, and `claude` subscription models) and
  **`pinned`** (defaults to `general`; **`Default Pinned`** lives in **Runs → Agents & Mail `#/agents`**).

Full flags, env vars, and per-backend behavior: [`../../docs/backends.md`](../../docs/backends.md).

## Build

```sh
npm --prefix mods/claude-mod run build
```

The build runs `tsc` for Core and `tsconfig.role-band.json`, runs `scripts/build-process-owner.cjs`,
then copies `makiWorkerPlugin.lua` to `dist/supervisor/`. Run all examples from the repository root.

## Run / Install

```sh
claude --plugin-dir ~/projects/SantaWork/mods/claude-mod
```

or install the `santaclaude` plugin through the repository's local marketplace
(`.claude-plugin/marketplace.json`, `source: ./mods/claude-mod`). Keep the checkout built at a
stable path (`SANTAWORK_ROOT` overrides the path if needed). **Plugin cache delegation:** a
long-lived Claude session pins `CLAUDE_PLUGIN_ROOT` to the plugin version it loaded at start; `run`
therefore checks `supervisor/pluginRoot.ts` (`newerInstalledEntry`, via
`~/.claude/plugins/installed_plugins.json`) and delegates to the newest installed copy's
`dist/index.js` so updated plugin code is used without restarting the session.

## Regenerate & Check

Commands and the generated `hooks/roleBandState.ts` are rendered from `templates/` — edit the
templates, never the generated files. The shared policy in `templates/boss-policy.json` includes
`verificationDiscipline` (one pass per applicable check per revision by default):

```sh
node scripts/render-harness.cjs --harness claude --out mods/claude-mod
node scripts/render-harness.cjs --harness claude --out mods/claude-mod --check
```

## Test

```sh
node mods/claude-mod/dist/test/test_santaclaude.js     # Core self-test including Maki (build first)
node --test tests/*.test.js                            # repository test suite (drives mods/claude-mod/dist)
```

## Documentation

[`../README.md`](../README.md) (mods hub) · [`../../README.md`](../../README.md) (system
overview) · [`../../docs/modes.md`](../../docs/modes.md) (`fast` / `pinned` pools & Jev) ·
[`../../docs/backends.md`](../../docs/backends.md) (worker CLI backends & Proxy Pool) ·
[`../../docs/worker-subagents.md`](../../docs/worker-subagents.md) (subagent scoping) ·
[`../../docs/agent-bus.md`](../../docs/agent-bus.md) (Agent Mail & SantaWork Network `#/network`)

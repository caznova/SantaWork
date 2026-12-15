# SantaWork for Codex (`codex-mod`)

> 🌐 **Language:** **English** | [ภาษาไทย](../../docs/th/mods/codex-mod.md)

This native plugin connects Codex CLI to SantaWork Mission Control (`http://127.0.0.1:19898`). It
provides 14 `$santa-*` skills, the generated Smart Boss policy, connection config, and five
lifecycle hooks. It reuses the compiled SantaWork Core (`mods/claude-mod/dist`) and connects to
SantaWork's built-in in-process CPU Central Services (Worker-Memory, Knowledge Gate, Skill-Resolver,
and Code-Index) with zero separate service or `launchd` `.plist` setup.

Build Core first from the repository root: `npm --prefix mods/claude-mod run build`.
The generated rules include `verificationDiscipline` from `templates/boss-policy.json` (run each
applicable check once per revision by default) and follow `response_language` in
`config/santawork.json` (configurable in **Settings `#/settings`**, default **`English`**).

## Connection Config (`mod-connection.json`)

`codex-mod` reads `<mod>/config/mod-connection.json` / `santawork.config.json` (or user overrides in
`~/.santawork/mods/codex-mod.json`, `~/.santawork/mod-connection.json`, or
`SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL`) to connect back to local or remote SantaWork
Mission Control (`http://127.0.0.1:19898` by default, LAN IP, or public Tailscale Funnel /
Cloudflare Tunnel URL). Copy the connection URL in 1 click from **Settings (`#/settings`)** or the
macOS app toolbar, or pass `--url <url> --token <tok>` to `install-plugin.sh`.

## Components

- **[`.codex-plugin/plugin.json`](./.codex-plugin/plugin.json)** — native Codex plugin manifest
  (`santaclaude`, `skills: ./skills/`, `requires_local_executor`).
- **`config/mod-connection.json` / [`santawork.config.json`](./santawork.config.json)** — default
  Mission Control connection settings (`http://127.0.0.1:19898`).
- **[`.claude-plugin/marketplace.json`](./.claude-plugin/marketplace.json)** and
  **[`.agents/plugins/marketplace.json`](./.agents/plugins/marketplace.json)** — local
  marketplace manifests (`santaclaude-codex`) so `codex plugin add santaclaude@santaclaude-codex`
  can register the plugin.
- **[`AGENTS.md`](./AGENTS.md)** — generated rules file: Smart Boss policy + command index.
  The installer wraps it in `<!-- SANTACLAUDE:START -->` / `<!-- SANTACLAUDE:END -->` markers
  inside `$CODEX_HOME/AGENTS.md`.
- **[`hooks/hooks.template.json`](./hooks/hooks.template.json) &
  [`hooks/adapter.cjs`](./hooks/adapter.cjs)** — 5 lifecycle hooks
  (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`). The template's
  `__CODEX_MOD_ROOT__` placeholder is substituted with the absolute mod path at install time.
- **`skills/santa-*/SKILL.md` (14 `$santa-*` skills)**: `santa-cancel`, `santa-diff`,
  `santa-forget`, `santa-goal`, `santa-index`, `santa-msg`, `santa-pool`, `santa-remember`,
  `santa-review`, `santa-rotate`, `santa-run`, `santa-status`, `santa-sync`, `santa-ui`.
- **[`test/test_adapter.cjs`](./test/test_adapter.cjs)** — isolated adapter test suite (uses
  temporary `SANTAWORK_HOME` directories, local mock services, and real compiled Core).

## Smart Boss guard

In project boss sessions, `PreToolUse` denies native fan-out tools **`spawn_agent`, `Agent`,
`Task`, and `Workflow`** and points the model at a SantaWork DAG plan (`$santa-run`) instead —
dispatching swarm tasks across the `fast` and `pinned` pools using `pi`/`maki` or native
`agy`/`muse`/`claude` subscription CLIs. Free sessions and swarm workers (`SANTA_SWARM=1`) bypass
the guard, as does the `~/.santawork/boss-mode-off` escape hatch. Direct edits and the shell stay
available to the boss.

## Installer behavior

`./mods/codex-mod/scripts/install-plugin.sh` (from a SantaWork checkout with
`mods/claude-mod/dist/index.js` built):

- Accepts optional `--url <url> --token <tok>` flags to write `~/.santawork/mods/codex-mod.json`.
- Works against `${CODEX_HOME:-$HOME/.codex}` (export `CODEX_HOME` for a custom profile).
- **Atomic merge into `hooks.json`**: replaces any previously installed SantaWork/SantaClaude hook
  commands — matching both the legacy `/codex-mod/hooks/adapter.cjs` and the current
  `/mods/codex-mod/hooks/adapter.cjs` paths — so re-installing never duplicates hooks and
  never touches other tools' hook groups. Writes are staged and published by rename.
- **`AGENTS.md`**: inserts/refreshes only the `SANTACLAUDE:START` / `SANTACLAUDE:END` block
  (the rest of your `AGENTS.md` is preserved; unbalanced markers abort with no change).
- **Skill symlinks**: links the 14 `santa-*` skills into `$CODEX_HOME/skills/`; refuses to
  replace an existing real skill directory.
- **Marketplace registration** (`codex plugin marketplace add` + `codex plugin add
  santaclaude@santaclaude-codex`) is best effort — a CLI or feature-gate error does not roll
  back the local files. For an offline install, set `SANTA_SKIP_CLI_INSTALL=1` to skip this
  step entirely.

Keep the checkout at a stable path: the hooks and skills reference it directly. Set
`SANTAWORK_ROOT` in the Codex environment if the built Core lives in a different checkout.
Node and Python 3 must be available to the hook process. Restart Codex after installation and
review any hook trust prompts before using `$santa-status`.

## What to expect

- **Session start** probes Mission Control at `http://127.0.0.1:19898` (or your configured connection
  URL). Boss sessions register with Mission Control and register the project folder with the built-in
  in-process CPU Code-Index watcher (`scripts/ensure-project-watcher.py`, zero `launchd` `.plist`).
  Central Skills starts clean (`0` skills, `0` inject stats) — host skills are never pushed
  automatically; sync is strictly opt-in via `$santa-sync` or **Brain → Skills (`#/skills`)** (which
  also offers **Clear Inject Stats** and **Clear Central Skills**).
- **Prompts** claim Agent Mail (across local sessions or **SantaWork Network `#/network`** peers) and
  load Core's Codex-specific context. Quick commands skip heavy enrichment. The first ordinary
  project turn includes the resolved plans and CLI paths; the policy itself lives in `AGENTS.md`.
- **Tool hooks** send telemetry to Mission Control and Knowledge Gate attestations. A project boss
  can edit and use the shell, but native agent fan-out is denied: use `$santa-run` instead.
- **Stop** spools a v2 lifecycle record to `~/.santawork/agent-bus/spool.jsonl` via `hook-spool.sh`
  (2 s timeout) and runs opt-in skill sync only for `~/.santawork/skills/own` and explicit
  `SANTAWORK_SKILL_SOURCES`.

## Install

```sh
./mods/codex-mod/scripts/install-plugin.sh
# Optional remote/LAN server connection:
# ./mods/codex-mod/scripts/install-plugin.sh --url https://your-tunnel.example --token <tok>
```

## Regenerate & Check

The rules file and skills are rendered from `templates/` — do not hand-edit the generated
Markdown:

```sh
node scripts/render-harness.cjs --harness codex --out mods/codex-mod
node scripts/render-harness.cjs --harness codex --out mods/codex-mod --check
```

## Verify

From the repository root:

```sh
node ./mods/codex-mod/test/test_adapter.cjs
```

## Uninstall

Remove the five SantaWork hook commands from `$CODEX_HOME/hooks.json`, the
`SANTACLAUDE:START` / `SANTACLAUDE:END` block from `$CODEX_HOME/AGENTS.md`, and the 14
`santa-*` skill symlinks from `$CODEX_HOME/skills/`. If registered, also run:

```sh
codex plugin remove santaclaude@santaclaude-codex
codex plugin marketplace remove santaclaude-codex
```

## Documentation

[`../README.md`](../README.md) (mods hub) · [`../../README.md`](../../README.md) ·
[`../../docs/modes.md`](../../docs/modes.md) · [`../../docs/backends.md`](../../docs/backends.md)

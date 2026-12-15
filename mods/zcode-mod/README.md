# SantaWork for ZCode (`zcode-mod`)

> 🌐 **Language:** **English** | [ภาษาไทย](../../docs/th/mods/zcode-mod.md)

The native ZCode 0.17.1 plugin connects ZCode sessions to SantaWork Mission Control
(`http://127.0.0.1:19898`), Agent Mail (across **SantaWork Network `#/network`**), built-in CPU
Central Services (curated Worker-Memory, Knowledge Gate, JIT Skill-Resolver, and Code-Index), and
the multi-model DAG swarm harness. It reuses the compiled SantaWork Core (`mods/claude-mod/dist`)
in your checkout; installing the plugin does not install or build Core.

Build Core first from the repository root: `npm --prefix mods/claude-mod run build`.
The generated rules include `verificationDiscipline` from `templates/boss-policy.json` (run each
applicable check once per revision by default) and respect `response_language` in
`config/santawork.json` (configurable in **Settings `#/settings`**, default **`English`**).

## Connection Config (`mod-connection.json`)

`zcode-mod` reads `<mod>/config/mod-connection.json` / `santawork.config.json` (or user overrides in
`~/.santawork/mods/zcode-mod.json`, `~/.santawork/mod-connection.json`, or
`SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL`) to connect back to local or remote SantaWork
Mission Control (`http://127.0.0.1:19898` by default, LAN IP, or public Tailscale Funnel /
Cloudflare Tunnel URL). Copy the connection URL in 1 click from **Settings (`#/settings`)** or the
macOS app toolbar, or pass `--url <url> --token <tok>` to `install-plugin.sh`.

## Components

- **[`.zcode-plugin/plugin.json`](./.zcode-plugin/plugin.json)** — native ZCode plugin manifest
  (`santaclaude`).
- **`config/mod-connection.json` / [`santawork.config.json`](./santawork.config.json)** — default
  Mission Control connection settings (`http://127.0.0.1:19898`).
- **`.claude-plugin/`** — local marketplace manifest (`.claude-plugin/marketplace.json`,
  `santaclaude-zcode`) used by `zcode plugins marketplace add` / `plugins install
  santaclaude@santaclaude-zcode`.
- **[`hooks/hooks.json`](./hooks/hooks.json) & [`hooks/adapter.cjs`](./hooks/adapter.cjs)** —
  lifecycle hook registration and the stdin/stdout adapter that translates ZCode's payloads to
  Core (ZCode 0.17 provides Claude-compatible snake_case hook fields alongside its native
  fields). Hook commands run via `${ZCODE_PLUGIN_ROOT}/hooks/adapter.cjs`. `SessionStart` wakes
  Mission Control (`:19898`) and registers the project folder with the built-in in-process CPU
  Code-Index watcher (`scripts/ensure-project-watcher.py` — zero `launchd` `.plist` daemons).
  Central Skills starts clean (`0` skills, `0` inject stats) with no automatic background push of
  host skills; skill syncing is strictly opt-in via `/santa-sync` or **Brain → Skills (`#/skills`)**
  (which also offers **Clear Inject Stats** and **Clear Central Skills**).
- **[`rules/AGENTS.md`](./rules/AGENTS.md)** — generated Smart Boss policy + command index,
  installed inside `SANTACLAUDE:START` / `SANTACLAUDE:END` markers in `$ZCODE_HOME/AGENTS.md`.
- **`skills/santa-*/SKILL.md` (14 `/santa-*` skills)**: `santa-cancel`, `santa-diff`,
  `santa-forget`, `santa-goal`, `santa-index`, `santa-msg`, `santa-pool`, `santa-remember`,
  `santa-review`, `santa-rotate`, `santa-run`, `santa-status`, `santa-sync`, `santa-ui` — symlinked
  under `$ZCODE_HOME/skills/`.
- **`$ZCODE_HOME/santawork-root`** — written by the installer; records the **repository
  root** (the directory containing `mods/claude-mod` or `.git` — not `mods/` itself) so
  ZCode's cached plugin copy can still resolve Core (`SANTAWORK_ROOT`) and the checkout after updates.

## ZCode 0.17.1 hook behavior

`hooks/hooks.json` registers **7 hook events**; ZCode 0.17.1 runs **5 active hooks**:

| Event | State in 0.17.1 |
|---|---|
| `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop` | Active |
| `SessionEnd`, `SubagentStop` | Registered & tested, but **unsupported** — `zcode plugins list --json` reports `plugin_hook_unsupported_event` for them |

Both end handlers are implemented and exercised by the test suite directly, but this release
will not invoke them: do not rely on automatic end-of-session or subagent cleanup. `Stop` ends a
turn, not a session, so the adapter does not use it as a substitute. `plugins validate` checks
the manifest, not `hooks/hooks.json`.

## Smart Boss guard

In project boss sessions, `PreToolUse` denies native fan-out tools **`Agent`, `Task`,
`Workflow`, `DynamicWorkflow`** with a reason pointing at the DAG plan directory and the
SantaWork CLI (`/santa-run`, routing across the `fast` and `pinned` pools via `pi`/`maki` or native
`agy`/`muse`/`claude` subscription CLIs). The guard only applies to the Boss; it skips free sessions
and swarm workers (`SANTA_SWARM=1`) and respects the `~/.santawork/boss-mode-off` flag.

## Environment variables

| Variable | Meaning |
|---|---|
| `ZCODE_HOME` | ZCode profile directory (default `~/.zcode`). |
| `ZCODE_STORAGE_DIR` | In 0.17.1 the native marketplace uses `STORAGE_DIR`, not `ZCODE_HOME` — the installer sets it to the same value; when running a custom ZCode profile, export both with the same value. For `plugins enable`, the installer also maps a temporary home's `.zcode` to the custom profile. |
| `ZCODE_CJS` | ZCode CLI entry (default `/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs`; falls back to `zcode` on `PATH`). |
| `SANTA_SKIP_CLI_INSTALL=1` | Install rules and skill links without touching the native marketplace (no `plugins validate/marketplace add/install/enable`). |

## Install

From a persistent SantaWork checkout with Node.js on `PATH` and `mods/claude-mod/dist/index.js`
built, run:

```sh
./mods/zcode-mod/scripts/install-plugin.sh
# Optional remote/LAN server connection:
# ./mods/zcode-mod/scripts/install-plugin.sh --url https://your-tunnel.example --token <tok>
```

The installer updates only the `SANTACLAUDE:START` / `SANTACLAUDE:END` block in
`$ZCODE_HOME/AGENTS.md`. It links the 14 bundled skills under `$ZCODE_HOME/skills/` (refusing to
replace a real skill directory), writes `$ZCODE_HOME/santawork-root`, validates the native
manifest, registers this directory as a local marketplace, and enables
`santaclaude@santaclaude-zcode`. Restart your ZCode session, then try `/skill santa-run`. Under
`~/projects/`, Smart Boss permits localized edits but directs parallel work through the
SantaWork DAG harness.

If neither CLI entry is available, the installer leaves rules and skills in place but does not enable hooks.
Re-run the installer after updating or moving the checkout. Inspect
`zcode plugins list --json` for `enabled`, `hookDetails`, and plugin diagnostics.

## Regenerate & Check

The rules and skills are rendered from repository templates (`templates/`). Do not hand-edit
the generated Markdown:

```sh
node scripts/render-harness.cjs --harness zcode --out mods/zcode-mod
node scripts/render-harness.cjs --harness zcode --out mods/zcode-mod --check
```

## Verify

```sh
node ./mods/zcode-mod/test/test_adapter.cjs
```

The suite drives all 7 registered hook events (including the unsupported `SessionEnd` /
`SubagentStop` handlers) with temporary `SANTAWORK_HOME` directories and mock services, and asserts
the `plugin_hook_unsupported_event` diagnostics for 0.17.1.

## Disable / Uninstall

- **Disable runtime hooks** (rules and skill links remain):
  `zcode plugins disable santaclaude@santaclaude-zcode`
- **Uninstall fully:** remove the `SANTACLAUDE:START` / `SANTACLAUDE:END` block from
  `$ZCODE_HOME/AGENTS.md`, the 14 `santa-*` symlinks from `$ZCODE_HOME/skills/`, and
  `$ZCODE_HOME/santawork-root`; then, if registered,
  `zcode plugins uninstall santaclaude@santaclaude-zcode` and
  `zcode plugins marketplace remove santaclaude-zcode`.

## Documentation

[`../README.md`](../README.md) (mods hub) · [`../../README.md`](../../README.md) ·
[`../../docs/modes.md`](../../docs/modes.md) · [`../../docs/backends.md`](../../docs/backends.md)

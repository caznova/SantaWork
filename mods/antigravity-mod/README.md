# SantaWork — Antigravity Harness Adapter (`antigravity-mod`)

> 🌐 **Language:** **English** | [ภาษาไทย](../../docs/th/mods/antigravity-mod.md)

Native Google Antigravity plugin connecting Antigravity sessions to SantaWork Core (`mods/claude-mod` —
Mission Control on `http://127.0.0.1:19898`, DAG Swarm Harness, Curated Worker-Memory, Central
Skill-Resolver, Code-Index, and Agent Mail) **without modifying any SantaWork Core files**.

Build Core first from the repository root: `npm --prefix mods/claude-mod run build`.
The generated rules include `verificationDiscipline` from `templates/boss-policy.json` (run each
applicable check once per revision by default) and respect the `response_language` setting in
`config/santawork.json` (configurable in **Settings `#/settings`**, default **`English`**).

## Connection Config (`mod-connection.json`)

`antigravity-mod` reads `<mod>/config/mod-connection.json` / `santawork.config.json` (along with
user overrides in `~/.santawork/mods/antigravity-mod.json`, `~/.santawork/mod-connection.json`,
or `SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL`) to connect back to local or remote
SantaWork Mission Control (`http://127.0.0.1:19898` by default, LAN IP, or public Tailscale Funnel /
Cloudflare Tunnel URL). Copy the connection URL in 1 click from **Settings (`#/settings`)** or the
macOS app toolbar, or pass `--url <url> --token <tok>` to `install-plugin.sh`.

## Components

- **[`plugin.json`](./plugin.json)**: Antigravity plugin manifest (`santaclaude`).
- **`config/mod-connection.json` / [`santawork.config.json`](./santawork.config.json)**: default
  connection settings (`http://127.0.0.1:19898`), overridable per user in `~/.santawork/`.
- **[`hooks.json`](./hooks.json) & [`hooks/adapter.cjs`](./hooks/adapter.cjs)**: camelCase
  stdin/stdout bridge for all 5 Antigravity lifecycle hooks:
  - `SessionStart`: Wakes Mission Control (`:19898` / configured server URL), registers the project
    folder with SantaWork's built-in in-process CPU Code-Index watcher via
    `scripts/ensure-project-watcher.py` (zero `launchd` `.plist` daemons), and registers the session.
    Central Skills starts completely clean (`0` skills, `0` inject stats) with no automatic
    background push of host skills unless explicitly opted in.
  - `PreInvocation`: Sets `ANTIGRAVITY_CONVERSATION_ID`, calls Core with `harness: 'agy'` once
    per user turn, claims Agent Mail verbatim, and records human remember requests. On the first
    project turn it creates the plans directory and binds `plans_dir` and `santa_cli` in one line.
    Antigravity already loads the Smart Boss instructions from [`rules/AGENTS.md`](./rules/AGENTS.md);
    the hook does not repeat them.
  - `PreToolUse`: Runs the Smart Boss fan-out guard (below). Direct edits, commands, and
    specialist subagents remain available. CLI shell calls retain a `CLAUDE_CODE_SESSION_ID`
    fallback.
  - `PostToolUse`: Sends native `run_command` arguments and transcript output (including
    `transcript_full.jsonl` for truncated output) to Core for attestation. Both tool hooks
    report events asynchronously.
  - `Stop`: Closes the turn for the next `PreInvocation`, runs opt-in skill sync only for
    configured `SANTAWORK_SKILL_SOURCES` / `~/.santawork/skills/own` (never pushing host harness
    skills unprompted), and appends v2 lifecycle records to `~/.santawork/agent-bus/spool.jsonl` via
    [`../claude-mod/hooks/hook-spool.sh`](../claude-mod/hooks/hook-spool.sh).
  - **`SANTA_SWARM=1`**: The adapter maps identity to role `swarm` — full swarm-worker
    awareness for headless `agy` workers spawned by `dagRunner`.
- Core renders Antigravity JIT skill tool names from `templates/harnesses.json` before assembling the prompt.
- **`skills/santa-*/SKILL.md` (14 skills, `/santa-*` prefix)**:
  `santa-cancel`, `santa-diff`, `santa-forget`, `santa-goal`, `santa-index`, `santa-msg`,
  `santa-pool`, `santa-remember`, `santa-review`, `santa-rotate`, `santa-run`, `santa-status`,
  `santa-sync`, `santa-ui` (with background `run_command` + Reactive Wakeup for `wait <pipelineId>`).
  Skill syncing to Central Skills is strictly opt-in via `/santa-sync` or **Brain → Skills (`#/skills`)**
  (which also offers **Clear Inject Stats** and **Clear Central Skills**).
- **[`rules/AGENTS.md`](./rules/AGENTS.md)**: generated Smart Boss policy + command index
  (rendered from `templates/`, do not hand-edit).
- **[`sidecars/mission_control/`](./sidecars/mission_control/sidecar.json)**: Auxiliary Pane
  UI extension powered by `sidecar_sdk`, rendering the live `👑 Boss` / `🐝 swarm` status band
  (generated [`sidecars/mission_control/roleBandState.mjs`](./sidecars/mission_control/roleBandState.mjs),
  rendered from `templates/roleBandState.mjs`) alongside the embedded SantaWork Mission Control
  Dashboard (`http://127.0.0.1:19898`).
- **[`test/test_adapter.cjs`](./test/test_adapter.cjs)**: isolated contract & signal test suite
  verifying every hook, sidecar module, and skill without touching Core.

## Smart Boss guard

In project boss sessions, `PreToolUse` denies native fan-out tools:

- **Blocked:** `swarm`, `run_workflow`, and `invoke_subagent` with `TypeName: self` on
  `Workspace: branch` or `Workspace: share`.
- **Bypasses:** free sessions (outside `~/projects`), swarm workers (`SANTA_SWARM=1`), other
  non-boss roles, and the `~/.santawork/boss-mode-off` escape hatch.

The deny response instructs the model to write a SantaWork DAG plan instead and dispatch it with
`/santa-run` (routing tasks across the `fast` and `pinned` pools using `pi`/`maki` or native
`agy`/`muse`/`claude` subscription CLIs). Tool hooks can run before Core is built — the adapter then
never publishes raw tool data.

## Regenerate rules and skills

Edit `templates/`, not the generated Markdown. From the repository root run:

```sh
node scripts/render-harness.cjs --harness agy --out mods/antigravity-mod
node scripts/render-harness.cjs --harness agy --out mods/antigravity-mod --check
```

The check compares generated files byte-for-byte and allows the known plugin runtime files to
coexist with them. The adapter requires a multi-harness Core build (`mods/claude-mod/dist`) for
native `santa-*` policy, `run_command` attestation, renewable first-turn reservations, and
separate mail claim and acknowledgement. Rebuild Core before updating the adapter.

## Install & Verify

```sh
sh ./mods/antigravity-mod/scripts/install-plugin.sh
# Optional remote/LAN server connection:
# sh ./mods/antigravity-mod/scripts/install-plugin.sh --url https://your-tunnel.example --token <tok>
node ./mods/antigravity-mod/test/test_adapter.cjs
```

The installer symlinks this directory to `${ANTIGRAVITY_PLUGINS_DIR:-$HOME/.gemini/config/plugins}/santaclaude`
(it refuses to overwrite a real directory). Keep the checkout built and in place (`SANTAWORK_ROOT`
overrides the checkout path if needed). The tests use temporary homes (`SANTAWORK_HOME`), local mock
services, and real compiled Core.

## Uninstall

Remove the plugin symlink created by the installer:

```sh
rm "${ANTIGRAVITY_PLUGINS_DIR:-$HOME/.gemini/config/plugins}/santaclaude"
```

## Documentation

[`../README.md`](../README.md) (mods hub) · [`../../README.md`](../../README.md) ·
[`../../docs/modes.md`](../../docs/modes.md) · [`../../docs/backends.md`](../../docs/backends.md)

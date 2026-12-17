# SantaWork Worker CLI Backends & Harness Independence

> 🌐 **Language:** **English** | [ภาษาไทย](th/backends.md)

A Boss mod controls how you submit work. The pool entry determines how the worker runs. A Codex Boss can dispatch one task to `claude/sonnet` (native Claude subscription) and another to a Custom Provider API model through `pi` or `maki`.

Source of truth: `mods/claude-mod/src/supervisor/cliBackends.ts`, `piWorkerExtension.ts`, `makiWorkerPlugin.lua`, `dagRunner.ts`, `cliSlots.ts`, `supervisorBridge.ts`, `dashboard/server.py`, `dashboard/svc_chat.py`, `dashboard/maki_boss_plugin.lua`, `dashboard/provider_gateway.py`, and `templates/harnesses.json`.

For pool routing modes (`fast` and `pinned` + Jev) and Smart Boss Mode policies, see [modes.md](modes.md). For native Claude subscription worker subagent scoping, see [worker-subagents.md](worker-subagents.md). For cross-host / cross-session Agent Mail, see [agent-bus.md](agent-bus.md).

---

## 1. Boss, worker and server connections

### Boss Harnesses (5 Interactive IDE / CLI Mods under `mods/`)

You can talk to SantaWork through any of **5 harness mods** — SantaWork is not tied to Claude Code:

| Harness | Mod | Rules File | Slash Prefix |
|---|---|---|---|
| Claude Code | `mods/claude-mod` | `CLAUDE.md` | `/santaclaude:` |
| Antigravity | `mods/antigravity-mod` | `rules/AGENTS.md` | `/santa-` |
| Codex | `mods/codex-mod` | `AGENTS.md` | `$santa-` |
| Pi | `mods/pi-mod` | `AGENTS.md` | `/santa-` |
| ZCode | `mods/zcode-mod` | `rules/AGENTS.md` | `/santa-` |

All five mods share the same core runtime (`mods/claude-mod/dist`) and SSOT policy templates (`templates/boss-policy.json`, `templates/harnesses.json`, parameterized dynamically by `response_language` — default **`English`**, configurable in **Settings `#/settings`**); each mod adapts only the harness-specific surface (tool names, hooks, and slash prefix).

### Worker routing & Provider Color Strips

`cliFor()` dispatches each pool entry along one of **two execution paths** based on how the model is provided (zero external router dependency):

- **CLI-based models (`agy`, `muse`, `claude` subscription)**: SantaWork **wraps and invokes that native CLI executable directly** using the signed-in subscription account on the worker host. Changing the Backend Worker Harness does **not** affect native `agy`, `muse`, or `claude` entries.
- **API-based models (`custom_providers` in `#/providers`)**: SantaWork runs **`pi`** or **`maki`** (`engine_policy.default_cli`) as the worker harness to drive the API endpoint configured in **Models → Custom Providers (`#/providers`)** (`claude` was removed as a backend worker CLI harness while remaining a native CLI subscription provider). Neither `pi` nor `maki` is a provider ID.
- **Provider & CLI Color Strips (`--prov-color`)**: across **Models → Pools (`#/pool`)** and **Models → Custom Providers (`#/providers`)**, color strips visually distinguish `agy`, `muse`, `claude` (Claude subscription model list), and each Custom Provider.

![Model Pools & Pi/Maki API Worker Harness](images/model-pools.png)

![Custom API Providers & Proxy Pool Failover](images/custom-providers.png)

The stock **`fast`** rotation uses `agy/gemini-4-hydrogen`, `claude/sonnet`, `muse/muse-wonder-1.0`. The single initial **`pinned`** card, `general`, contains `agy/gemini-4-carbon`, `claude/opus`, `claude/sonnet`, `muse/muse-wonder-1.0` — serving as both `default_job` and **`Default Pinned`** (`mode_routes.pinned.default_boss`, configured on **Runs → Agents & Mail `#/agents`** via `POST /api/pools/default-pinned`).

All five worker CLIs (`claude`, `pi`, `maki`, `agy`, `muse`) receive the same core worker context injected by `dagRunner.ts`: task prompt, Worker-Memory block (with per-attempt run token), staged task skills, Code Index CLI note, shared-host process/git safety rules, hard time budget, and **Worker Verification Discipline** (`WORKER_VERIFICATION_DISCIPLINE` — run only checks relevant to the actual diff once per code revision, skip rebuilds on docs-only changes, and re-run only when relevant code changed, a check failed, or evidence is missing).

### Dashboard WebChat Backends (`#/chat`, `dashboard/svc_chat.py`)

Mission Control's **Chat (`#/chat`)** runs interactive Boss/user sessions on **`pi`** or **`maki`** (`_VALID_CLIS = ("pi", "maki")`, selected by `engine_policy.default_cli` with editable binary paths `engine_policy.cli_paths` on **Models → Pools `#/pool`**). Both WebChat harnesses inject built-in Code Index context, clean opt-in Central Skills, Worker-Memory recall, and the configured `response_language` from **Settings (`#/settings`)**.

### Server connection per mod & built-in Central Services

Mods connect to the SantaWork server (`http://127.0.0.1:19898`, `SANTAWORK_PORT=19898`, runtime data `~/.santawork/` via `SANTAWORK_HOME`) using `SANTAWORK_DASHBOARD_URL` (or `SANTAWORK_SERVER_URL` / `SANTAWORK_AUTH_TOKEN`), `~/.santawork/mod-connection.json`, `<mod>/config/mod-connection.json`, `~/.santawork/mods/<mod>.json`, and `mods/<mod>/santawork.config.json`. Copy the local or active remote Mod Connect URL in one click from **Settings (`#/settings`)** or the native macOS app toolbar (`apps/macos/dist/SantaWork.app`), or inspect via `node mods/claude-mod/dist/index.js mod-config --mod <mod>`.

The SantaWork server runs **Worker-Memory + Knowledge Gate + Memory Reorganizer**, **clean opt-in Central Skill-Resolver** (starting at `0` skills / `0` injected stats, with **Clear Inject Stats** & **Clear Central Skills** in `#/skills`), and **Code-Index + folder watcher** 100% built-in on CPU (`dashboard/central/`, `~/.santawork/central/*.db`, ONNX `CPUExecutionProvider` with `onnx-community/embeddinggemma-300m-ONNX`) — with zero `launchd` `.plist` services and zero Telegram notifications. Paired peers in **Network (`#/network`, `/api/network/*`, CLI `network` / legacy `mesh` alias)** forward Central Service calls to the elected **Master** node without changing worker CLIs.

## 2. Configure an API worker, binary paths & Proxy Pool

1. Install `pi` or `maki` on the worker host. On **Models → Pools (`#/pool`)**, select **Backend Harness** (`engine_policy.default_cli`: `pi` or `maki`, default `maki`) and optionally set explicit **`Pi` and `Maki` binary paths** (`engine_policy.cli_paths.pi` / `engine_policy.cli_paths.maki`). Binary resolution order is `SANTA_<CLI>_BIN` → `engine_policy.cli_paths[cli]` → `PATH` → `~/.local/bin/<cli>`. (An explicit configured path in `cli_paths` is authoritative; if only one harness is installed and no broken path is forced, `resolveEffectiveDefaultCli` falls back between `maki` and `pi`, never to `claude`.)
2. On **Settings → Proxy Pool (`#/proxies`, `/api/proxies*`)**, optionally register centralized HTTP, HTTPS, or SOCKS5 proxies and test connectivity.
3. On **Models → Custom Providers (`#/providers`)**, enter a provider ID, base URL, API key (stored privately in `~/.santawork/provider-secrets.json`), and API format (`openai-completions`, `openai-responses`, or `anthropic-messages`). Assign an ordered list of proxies (`proxy_ids`) from the **Proxy Pool** for automatic failover — proxied worker requests route through `/api/provider-gateway/<id>` on SantaWork without affecting other providers.
4. Click **Refresh Model List** (`/api/providers/<id>/refresh-models`) or enter model IDs manually, use per-model **Ignore / Include** toggles (`ignored_models`) to hide unwanted models from `#/pool`, and add the desired `<provider>/<model>` entries to the `fast` or `pinned` pools. Running worker attempts retain the CLI they launched with.

---

## 3. Deep Dive: `pi` Worker Backend

### Isolated Per-Attempt Agent Directory (`preparePiAgentDir`)

- Each attempt creates a fresh directory under `~/.santawork/pi-workers/<uuid>/` (**dir `0700`, files `0600`**) and **deletes it after the attempt finishes** (including on error).
- Contains a freshly generated `models.json`, optional scoped `mcp.json`, and optional symlinks to host `auth.json` and `bin` from `~/.pi/agent`.
- Pointed to via `PI_CODING_AGENT_DIR` — never modifies the user's `~/.pi/agent` and **never merges untrusted `.pi/mcp.json` from a repo checkout** into the task's MCP allowlist.

### Per-attempt `models.json`

- The runner writes the provider ID, resolved base URL (or `/api/provider-gateway/<id>` when `proxy_ids` are attached), and API format. The key is referenced as `$SANTA_PI_GATEWAY_KEY`, never written to disk in `models.json`.
- **`contextWindow`:** `1000000` if the model ID contains `[1m]`, otherwise `200000` (`maxTokens: 32000`).

### CLI Flags Used by the Runner

```text
pi --mode json --print --no-session --no-approve --no-context-files --no-skills \
   [--skill <taskSkillsDir>] \
   (-e builtin:mcp | --no-mcp) --no-extensions -e <piWorkerExtension.js> \
   --provider <provider-id> --model <id> [--thinking <effort>]
```

- `--mode json --print`: NDJSON event stream (`PiStreamLog` tracks `session`, `message_update`, `tool_execution_end`, `message_end`, `agent_settled`).
- `--no-session --no-approve --no-context-files --no-skills --no-extensions`: Disables ambient discovery and loads only the compiled `piWorkerExtension.js` from `mods/claude-mod/dist/supervisor/`.
- `--thinking <e>`: Passed when effort is in `minimal|low|medium|high|xhigh|max` (other values omitted).
- Prompt is delivered via `stdin`.

### Telemetry, Attestation & Turn Cap (`piWorkerExtension.ts`)

- **Live tool telemetry:** Posts `PreToolUse` / `PostToolUse` to `http://127.0.0.1:<SANTAWORK_PORT|SANTA_DASHBOARD_PORT|19898>/api/events` (best-effort, 700ms timeout) with `worker_cli: "pi"`, **secret redaction** (`redactWorkerSecrets`, truncated to 4000 chars), and `SANTA_PARENT_SESSION` / `SANTA_TASK_ID` attribution.
- **Knowledge Gate bash attestation:** Every `bash` tool call is checked via `attestationForToolCall` → `SantaServicesBridge.attest()` (1.2s timeout).
- **`SANTA_PI_MAX_TURNS` enforcement:** Blocks tool calls with `maxTurns reached` once `turns > maxTurns` (from spec `maxTurns` or env `SANTA_WORKER_MAX_TURNS`).

### Environment Variables & Path Config

| Env / Config | Purpose |
|---|---|
| `SANTA_PI_BIN` / `engine_policy.cli_paths.pi` | Explicit path to `pi` binary (editable in `#/pool`; fallback: `PATH`, then `~/.local/bin/pi`) |
| `SANTA_PI_GATEWAY_KEY` | Per-attempt provider or gateway API key (never written to disk) |
| `SANTA_PI_MODEL` | Model ID for the current attempt |
| `SANTA_PI_MODEL_BADGE` | `provider/model` badge for telemetry |
| `SANTA_PI_MAX_TURNS` | Optional turn cap enforced by `piWorkerExtension.ts` |

---

## 4. Deep Dive: `maki` Worker Backend

### Isolated Per-Attempt XDG Directories (`prepareMakiAgentDir`)

- Each attempt creates `~/.santawork/maki-workers/<uuid>/{cfg,state,data}` (`0700`/`0600`), pointed to via `XDG_CONFIG_HOME`, `XDG_STATE_HOME`, and `XDG_DATA_HOME`, and removes the entire tree on exit. Never touches the user's Maki config.
- Generated files under `cfg/maki/`:
  - `providers.toml` and `plugin.toml` — provider base URL (or `/api/provider-gateway/<id>` for proxied Custom Providers) and plugin permissions.
  - `init.lua` — registers the selected provider, reads `SANTA_MAKI_GATEWAY_KEY` at runtime, sets thinking effort, and loads `santa_worker`.
  - `lua/santa_worker.lua` — copied from `mods/claude-mod/src/supervisor/makiWorkerPlugin.lua` (Pure Lua).
  - `mcp.toml` — converted from JSON `mcpServers` via `makiMcpToml` only when the task requests `mcpServers` (scoped MCP).
  - `skills/` — symlinks to staged task skills (each containing `SKILL.md`).

### CLI Flags Used by the Runner

```text
maki --print --output-format stream-json --verbose --include-partial-messages \
     --yolo --no-commands --model <provider-id>/<id> [--max-turns N] \
     --disallowed-tools task,task_stop,task_message,question,memory,todo_write[,skill]
```

- `--output-format stream-json`: Emits Claude-compatible stream-json (`MakiStreamLog` extends `StreamJsonLog`), distinguished by lowercase tool names (`"index"`, `"bash"`) vs Claude's PascalCase (`"Bash"`, `"Read"`), which `_task_cli` in `dashboard/server.py` uses for attribution.
- `--yolo`: Non-interactive approval posture matching headless worktree execution.
- `--no-commands`: Disables slash commands.
- `--max-turns N`: Opt-in from spec `maxTurns` / `SANTA_WORKER_MAX_TURNS`.
- `--disallowed-tools`: Always disables `task,task_stop,task_message` (subagents would escape telemetry), `question` (nobody to answer), `memory` (bypasses Knowledge Gate), and **`todo_write`** (burns extra turns with no TUI reader in headless `--print` runs). Also disables `skill` when no task skills are staged.

### Pure Lua Worker Plugin (`makiWorkerPlugin.lua`)

- **Telemetry:** Hooks `ToolStart`/`ToolDone` autocmds and `tool.bash.input`/`tool.bash.output` slots (skipping `ctx.receipt`) to asynchronously POST `PreToolUse`/`PostToolUse` (`worker_cli: "maki"`, secret-redacted, 4000-char cap) to `http://127.0.0.1:<port>/api/events` via `maki.net.request`.
- **Secret redaction:** Masks bearer tokens and worker credentials.
- **Knowledge Gate bash attestation:** In `tool.bash.output`, matches `index.js remember` + `saved mem_<16hex>` and POSTs directly to `/v1/knowledge/attestations` with `SANTA_WORKER_MEMORY_TOKEN` (Pure Lua — no Node subprocess).
- **Skill allowlist:** When `SANTA_MAKI_ALLOWED_SKILLS` is set, intercepts `tool.skill.input` to permit only the task's staged skill names (matched against frontmatter `name:` or folder name).

### Environment Variables & Path Config

| Env / Config | Purpose |
|---|---|
| `SANTA_MAKI_BIN` / `engine_policy.cli_paths.maki` | Explicit path to `maki` binary (editable in `#/pool`; fallback: `PATH`, then `~/.local/bin/maki`) |
| `SANTA_MAKI_GATEWAY_KEY` | Per-attempt provider or gateway API key (never written to disk) |
| `SANTA_MAKI_MODEL` | Model ID for the current attempt |
| `SANTA_MAKI_MODEL_BADGE` | `provider/model` badge for telemetry |
| `SANTA_MAKI_ALLOWED_SKILLS` | Comma-separated allowlist of staged task skill names |

---

## 5. Deep Dive: Native `claude` Subscription Worker Backend

`claude` is invoked **exclusively for native Claude Subscription pool entries** (`provider: "claude"`, catalog seeded from `CLAUDE_SUBSCRIPTION_MODELS` / `SANTAWORK_CLAUDE_MODELS` and rendered with its own provider color strip in `#/pool`). It is **not** used as a Backend Worker Harness (`engine_policy.default_cli` is `pi` or `maki` only).

- **Flags:**
  ```text
  claude --print --model <id> --output-format stream-json --verbose \
         --permission-mode bypassPermissions --settings <session-local JSON> \
         --disallowedTools EnterWorktree,ExitWorktree,Workflow \
         [--max-turns N] --include-partial-messages --disable-slash-commands \
         --strict-mcp-config --mcp-config <file|{"mcpServers":{}}> [--effort <e>]
  ```
  - `--permission-mode bypassPermissions`: Headless `--print` cannot prompt; the isolation boundary is the task worktree (`cwd`), not an OS sandbox.
  - `--settings`: Session-local `PreToolUse` hook for `Agent|Task` invoking `workerSubagents.js` (`timeout: 5`, `onFailure: "block"`). See [worker-subagents.md](worker-subagents.md).
  - `--disallowedTools EnterWorktree,ExitWorktree,Workflow`: Prevents nested worktrees and workflow fan-out.
  - `--disable-slash-commands`: Disables slash commands while retaining plugin hooks.
  - `--strict-mcp-config --mcp-config`: Empty MCP config by default; tasks requesting `mcpServers` receive a private config file (no secrets in argv).
  - `--effort <e>`: Passed when in `low|medium|high|xhigh|max` (`minimal` omitted).
  - `--max-turns N`: Opt-in from spec `maxTurns` / `SANTA_WORKER_MAX_TURNS`.
- Native `claude` explicitly clears `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, and `ANTHROPIC_API_KEY` so ambient environment variables can never hijack the host's signed-in Claude subscription.
- Prompt is delivered via `stdin`; `ANTHROPIC_MODEL` is set to the attempt model; `stream-json` feeds the liveness watchdog.

---

## 6. Deep Dive: `agy` & `muse` Native CLI Backends

### `agy` (Antigravity CLI)

- **Flags:** `agy --print= --input-format stream-json --output-format stream-json --model <base>-<effort> --dangerously-skip-permissions --disable-slash-commands` (prompt sent as a single NDJSON user record on `stdin`).
  - `--dangerously-skip-permissions`: Headless `agy` auto-denies shell commands it cannot prompt for; required so workers can run tests (same posture as Claude's `bypassPermissions`).
- **Model catalog discovery:** Runs `agy models` once per runner process (~10s timeout, cached per `PATH`) to learn available `<base>-<effort>` IDs. If discovery fails, launches directly with a warning; if `<base>-<e>` is absent from a valid catalog, skips immediately to the next model. Test override: `SANTA_AGY_MODELS` (comma/newline list or `FAIL`).
- **Event parsing:** `AgyStreamLog` (`init`, `step_update`, `result`; verdict checks `status: "SUCCESS"` and empty `denied_actions`).
- **Login hint:** `run \`agy\` once in a terminal to log in`.

### `muse` (Muse Code CLI)

- **Flags:** `muse exec --json --model <base or base-effort> --reasoning-effort <e> --workspace <worktree> --approval-mode never --no-foreign-personal-context -- "Read and follow the instructions in <promptFile>."`
  - `--approval-mode never`: Non-interactive execution while keeping Muse's own sandbox **on** — writes are strictly confined to `--workspace` (the task worktree).
  - `--no-foreign-personal-context`: Hides `~/.claude/skills` from Muse (Muse's own user skills remain visible).
- **Private prompt file delivery:** Because `muse` has no prompt-stdin, the runner writes the prompt to `~/.santawork/worker-prompts/<uuid>.txt` (**dir `0700`, file `0600`**) and deletes it after the attempt (stale files >48h are swept). Only the file pointer appears in `argv`.
- **Public catalog discovery:** Reads `~/.local/share/muse/model-catalog/6d657461__*.json` (requires a single file with `provider_id: "meta"`; never unions across profiles) to pick `<base>-<e>` or `<base>`; if unreadable, launches `<base>` directly with a warning.
- **Event parsing:** `MuseEventLog` (`run.model.configured`, `run.output.delta`, `tool.result`, `run.terminal.*`; detects auth failures via `authRequired|logged in|login|credential`).
- **Sandbox limits:** Writes only inside `--workspace` and cannot bind listening sockets (`needs: ["main-checkout"]` and `needs: ["sockets"]` automatically exclude `muse`).
- **Login hint:** `run \`muse login\` in a terminal`.

### Machine-Wide CLI Concurrency Caps (`engine_policy.cli_concurrency`, `cliSlots.ts`)

- Caps concurrent workers per CLI across all `/santa run` processes on the host (default in `config/santawork-default.json`: `{"agy": 4, "muse": 4, "claude": 4}`; omitted CLIs are unlimited). Tracked via `~/.santawork/slots/<cli>/<i>.lock` (`O_EXCL`) with 15s heartbeats and 60s stale-lock reclamation.
- Tasks pinned to a saturated CLI wait for a free slot; pool-routed tasks skip to an available model on another CLI (`pick: cli_cap` in the ledger).

---

## 7. Complete Worker CLI Capability & Comparison Matrix

| Capability | `pi` | `maki` | `claude` | `agy` | `muse` |
|---|---|---|---|---|---|
| **Provider** | Custom Providers (`#/providers`) | Custom Providers (`#/providers`) | Native `claude` subscription | Native `agy` subscription | Native `muse` subscription |
| **Selectable as `default_cli` / WebChat CLI** | Yes (+ `cli_paths.pi` in `#/pool`) | Yes (default, + `cli_paths.maki` in `#/pool`) | No (native subscription workers only) | No (native subscription workers only) | No (native subscription workers only) |
| **Proxy Pool failover (`#/proxies`)** | Yes (`proxy_ids` → `/api/provider-gateway/<id>`) | Yes (`proxy_ids` → `/api/provider-gateway/<id>`) | Direct subscription login | Direct subscription login | Direct subscription login |
| **Effort flag** | `--thinking <e>` (`minimal\|low\|medium\|high\|xhigh\|max`) | `always_thinking = "<e>"` in `init.lua` (`minimal\|low\|medium\|high\|xhigh\|max`) | `--effort <e>` (`low\|medium\|high\|xhigh\|max`) | Model ID `<base>-<e>` (checked against `agy models`) | `--reasoning-effort <e>` (+ `<base>`/`<base>-<e>` per catalog) |
| **Worktree / `main-checkout` writes** | Yes (`--no-approve`) | Yes (`--yolo`) | Yes (`bypassPermissions`) | Yes (`--dangerously-skip-permissions`) | Worktree only (`--workspace`; `main-checkout` excluded) |
| **Listening sockets** | Yes | Yes | Yes | Yes | No (`needs: ["sockets"]` excludes `muse`) |
| **Scoped MCP (task `mcpServers`)** | Per-attempt `mcp.json` + `-e builtin:mcp` (else `--no-mcp`) | Per-attempt `mcp.toml` (only when requested) | `--strict-mcp-config --mcp-config <file>` | Repo synced set (`mcpServers` ignored) | Repo synced set (`mcpServers` ignored) |
| **Task Skills** | Staged folder + `--skill <dir>` + skill prompt | Staged `skills/` in XDG dir + `SANTA_MAKI_ALLOWED_SKILLS` allowlist + skill prompt | Staged folder + skill prompt | Staged folder + skill prompt | Staged folder + skill prompt |
| **Code Index CLI** | Yes (worker note in prompt) | Yes | Yes | Yes | Yes |
| **Worker-Memory & Verification Discipline** | Injected in prompt (run token + `WORKER_VERIFICATION_DISCIPLINE`) | Same | Same | Same | Same |
| **Telemetry & Attestation** | `piWorkerExtension.ts` (Node) | `makiWorkerPlugin.lua` (Pure Lua) | Plugin hooks | Stream log only | Stream log only |
| **Subagent scoping** | No SantaWork scoping hook | Subagent tools (`task*`) disallowed | `Agent`/`Task` retained + `workerSubagents.js` hook (see [worker-subagents.md](worker-subagents.md)) | No SantaWork scoping hook | No SantaWork scoping hook |
| **Turn cap (`maxTurns`)** | `SANTA_PI_MAX_TURNS` in extension (opt-in) | `--max-turns N` (opt-in) | `--max-turns N` (opt-in) | Wall-clock watchdog only | Wall-clock watchdog only |
| **Default concurrent slots** | Unlimited | Unlimited | 4 | 4 | 4 |
| **Authentication** | Custom Provider API key | Custom Provider API key | Claude subscription login | Sign in via `agy` | `muse login` |

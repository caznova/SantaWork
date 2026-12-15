# SantaWork Modes — Complete System Guide

> 🌐 **Language:** **English** | [ภาษาไทย](th/modes.md)

This guide covers **all SantaWork modes** in two parts:

- **Part 1: Swarm Routing Modes (Pool Modes)** — **`fast`** and **`pinned`** (+ **Jev Auto-Picker**), which determine how each swarm task selects and fails over across native subscription models (`agy`, `muse`, `claude`) and Custom Provider API models (`pi` / `maki`).
- **Part 2: Session Operation Modes (Harness / Boss Modes)** — Smart Boss / Free Session / No-Project / Swarm Worker / escape hatch, which govern what an interactive or headless session is allowed to do and which human response language (`response_language`) it uses.

Every rule below is verified against the source code: `mods/claude-mod/src/supervisor/modelRouter.ts`, `dagRunner.ts`, `cliBackends.ts`, `jevJobPick.ts`, `swarmMode.ts`, `mods/claude-mod/scripts/jev_job_pick.py`, `config/santawork-default.json`, `templates/boss-policy.json`, `templates/harnesses.json`, `scripts/boss_policy.py`, and `scripts/render-harness.cjs`.

For CLI backend internals (`pi`, `maki`, `agy`, `muse`, `claude`) and Dashboard WebChat architecture, see [backends.md](backends.md). For native Claude subscription worker subagent scoping, see [worker-subagents.md](worker-subagents.md). For cross-host / cross-session Agent Mail, see [agent-bus.md](agent-bus.md).

---

# Part 1: Swarm Routing Modes (Pool Modes)

Pools are configured in `config/santawork.json` (local, gitignored; automatically seeded from `config/santawork-default.json`) under `mode_routes`, `custom_providers`, `proxy_pool`, `jev`, and `engine_policy`. Runtime state lives under `~/.santawork/` (`SANTAWORK_HOME`). `ModelRouter.refreshIfDirty()` **reloads automatically by file mtime on every pick and relay** — no server restart required.

SantaWork operates **only two pools** — **`fast`** and **`pinned`** (there is no `normal` / `shared_pool` mode and zero external router dependency). All pools store `agy` and `muse` model IDs as **base names** without effort suffixes (e.g. `gemini-4-hydrogen`, `gemini-4-carbon`, `muse-wonder-1.0`); loading strips any legacy `-minimal|-low|-medium|-high|-xhigh|-max` suffix and collapses duplicate variants within a pool or card.

In Mission Control (**Models → Pools `#/pool`** and **Models → Custom Providers `#/providers`**), **Provider & CLI Color Strips** (`--prov-color`) visually distinguish `agy`, `muse`, `claude` (Claude subscription model list), and each Custom Provider.

## `fast` Mode — Round-Robin for Speed

- **Selection rule:** Plain round-robin — equal turns across eligible unbenched entries in config order (`mode_routes.fast.rotation`). Any legacy `weight` key is ignored; every entry gets an equal turn.
- **Default clean list:** `agy/gemini-4-hydrogen`, `claude/sonnet`, `muse/muse-wonder-1.0`.
- **Cursor:** Persisted per pipeline (`scope = pipelineId`, stored in `~/.santawork/pool-fast-<scope>.json`) — the next task in the same pipeline continues from the model after the previous pick.
- **Effort:** Controlled by `mode_routes.fast.effort` (`"low"` | `"medium"` | `"high"`; seeded as `"medium"` in `config/santawork-default.json`, defaulting to `"low"` if omitted). Task-level `"effort"` in the spec is ignored for `fast`.
- **Manual rotation (`/santa rotate [fast]`):** Advances the `fast` cursor by one turn so the next dispatch lands on the following model. Only `fast` has a deterministic turn order to skip (`pinned` uses uniform random draws, so `peek()` returns `null` and `rotate()` is a no-op).

```json
{
  "mode_routes": {
    "enabled": ["fast", "pinned"],
    "fast": {
      "effort": "medium",
      "rotation": [
        { "provider": "agy", "model": "gemini-4-hydrogen" },
        { "provider": "claude", "model": "sonnet" },
        { "provider": "muse", "model": "muse-wonder-1.0" }
      ]
    }
  }
}
```

## `pinned` Mode — Job Cards & `Default Pinned`

- **Job cards (`mode_routes.pinned.cards`):** Each card has a `title`, `description`, one or more job `names` (each with an optional per-name `description`), and a shared `models` list.
- **Default clean card:** SantaWork ships with a single clean **`general`** card (`default_job: "general"`, `default_boss: "general"`) containing `agy/gemini-4-carbon`, `claude/opus`, `claude/sonnet`, and `muse/muse-wonder-1.0`.
- **`Default Pinned` (`mode_routes.pinned.default_boss`):** Configured directly on **Runs → Agents & Mail (`#/agents`)** via `POST /api/pools/default-pinned` (formerly labeled `Default boss`). Selects which pinned card spawns incoming Agent Mail Boss sessions.
- **Selection rule — uniform random avoiding recent failures (`pickPinnedCandidate`):** Pinned mode performs a **uniform random draw** among eligible unbenched models in the matched card, **preferring models that have not failed recently** across tasks and pipelines:
  - Recent failures are persisted in `~/.santawork/pinned-recent-failures.json` with a default TTL of **10 minutes** (`PINNED_RECENT_FAILURE_TTL_MS`, configurable via `engine_policy.pinned_failure_avoid_minutes`).
  - This is **soft avoidance only** — it does not bench the model or modify `model-cooldowns.json`.
  - If every candidate in the card has failed within the TTL window, the router avoids the most recent failure(s) if possible; otherwise it draws uniformly from all candidates.
  - A successful attempt immediately clears that base model's recent-failure record (`clearPinnedFailure`), restoring full eligibility on the next draw.
  - Because selection is randomized, `peek()` returns `null` for `pinned`.
- **Card-scoped relay (`failover`):** On failure, relay draws uniformly from **untried** eligible models inside the **same card** (still avoiding recent failures). When all models in the card are exhausted, the task fails — **it never falls back to `fast`**.
- **Per-task effort:** Set `"effort"` in the task spec (`"low"` | `"medium"` | `"high"`, default `"medium"`; any other value is a task error). Only `pinned` honors spec-level `"effort"`.
- **`default_job` & job name rules:** Job names must match `^[a-z0-9][a-z0-9_-]{0,31}$`. `default_job` is used when neither task nor spec specifies `"job"`. Legacy `mode_routes.pinned.jobs` maps still load automatically as one card per job.
- **Validation & duplicate handling:** Duplicate job names across cards emit a load warning (`duplicate job name ... first card wins`), and **referencing a duplicated name in a spec fails at launch**. Unknown job names fail with an error listing valid names grouped by card (`jobsGroupedByCard`).

```json
{
  "mode_routes": {
    "enabled": ["fast", "pinned"],
    "pinned": {
      "jev": false,
      "default_job": "general",
      "default_boss": "general",
      "cards": [
        {
          "title": "general",
          "description": "General software engineering, analysis, debugging, and operations tasks.",
          "names": [
            { "name": "general", "description": "Default general-purpose job card." }
          ],
          "models": [
            { "provider": "agy", "model": "gemini-4-carbon" },
            { "provider": "claude", "model": "opus" },
            { "provider": "claude", "model": "sonnet" },
            { "provider": "muse", "model": "muse-wonder-1.0" }
          ]
        }
      ]
    }
  }
}
```

**Job resolution chain:** task `"job"` > top-level spec `"job"` > `mode_routes.pinned.default_job`. (When Jev is enabled — see below — task/spec `"job"` serves as a *hint* in the state text.)

## Jev Auto-Picker (`mode_routes.pinned.jev: true`, `#/settings`, `/api/jev`)

When a task enters the `pinned` pool for the first time with `mode_routes.pinned.jev: true`, **Jev automatically classifies the task into a job name** via a single Choice query:

- **Default preset (`OpenCode Free — jev-1.13-free`):** Configured in `config/santawork.json` under `"jev"` and editable in **Settings (`#/settings`)** (`/api/jev` / `/api/svc/settings/jev`), with a **Test Jev** button (`/api/svc/settings/jev_test`):
  - **OpenCode Free (default):** `provider: "opencode"`, endpoint `https://opencode.ai/zen/v1/systemone`, model `jev-1.13-free`, `Authorization: Bearer public` (or a custom key stored in `~/.santawork/provider-secrets.json` / `OPENCODE_API_KEY`).
  - **TypeSafe Cloud:** `provider: "typesafe"`, endpoint `https://api.typesafe.ai/v1/systemone`, model `jev-latest`.
  - **Vercel AI Gateway:** `provider: "vercel"`, endpoint `https://ai-gateway.vercel.sh/typesafe/v1/systemone`, model `typesafe-ai/jev`.
  - **Custom URL:** `provider: "custom"` with user-specified endpoint, model, API key, and optional `jev.proxy_ids` failover from **Settings → Proxy Pool (`#/proxies`)**.
- **Options:** All configured job names across all cards (up to **254 names**; exceeding `MAX_JEV_JOB_NAMES` falls back immediately with `jev unavailable (too_many_names)`). Each option's text is `name.description || card.description || name`.
- **Transport & resilient fallback:** Invokes local helper `mods/claude-mod/scripts/jev_job_pick.py` (default hard timeout **5 seconds**, `SIGKILL` on expiry). On primary route error, falls back to direct TypeSafe (when configured) and then to `task.job > spec.job > default_job` (`jev unavailable (<reason>) -> job <job>`). Jev can never stall or fail a task.
- **Privacy guarantee:** Egress is strictly limited to `jevStateText` in `dagRunner.ts`: **task title + first 500 characters of the task prompt + optional suggested job hint + job names/descriptions**. No memory block, handoff note, skill prompt, or preamble is ever sent.
- **Once per task:** Relays reuse the card chosen on the first pinned pick. Every result is logged in the live log and `~/.santawork/model-attempts.jsonl`.

## Mode Ticks (`mode_routes.enabled`) & Mode Resolution Precedence

**Enabled mode ticks (`mode_routes.enabled`):** Controls which pools SantaWork dispatches to. **`pinned` is ALWAYS enabled**; `fast` can be toggled on or off (default `["pinned", "fast"]`). Ticks are **read live from `config/santawork.json` on every pick and relay**; in-flight attempts are never killed when ticks change.

**Step 1 — Requested mode (fixed at launch by `swarmMode.assignModes`, first hit wins):**

1. Task `"mode"` (a task with `"job"` and no `"mode"` implicitly requests **`pinned`**; combining `"job"` with `mode: "fast"` is a **launch error** via `jobModeConflict`)
2. CLI `--mode fast|pinned` (or `--mode=`; any invalid value is an error, never a silent fallback)
3. Top-level spec `"mode"`
4. No request (`null` — defaults cleanly to **`pinned`** so upstream implementation tasks are never silently demoted to `fast`)

**Step 2 — Effective pool (re-resolved live on every pick/relay by `resolvePool`):**

- If the requested pool is enabled in `mode_routes.enabled`, use it.
- If `fast` was requested while `fast` is disabled, remap to **`pinned`** (strict priority **`pinned > fast`**) and log `pool: pinned (requested fast, fast disabled)`.
- If nothing was requested, dispatch to **`pinned`**.

## Providers, Proxy Pool, Cooldowns & `default_cli`

- **Reserved native subscription providers (`agy`, `muse`, `claude`):** Always run on their own native CLI (`agy`, `muse`, `claude`) using the host's signed-in subscription.
- **Custom Providers (`#/providers`) & Proxy Pool (`#/proxies`):** Custom API providers (`custom_providers` in `config/santawork.json`, secrets in `~/.santawork/provider-secrets.json`) support `openai-completions`, `openai-responses`, and `anthropic-messages`. Each Custom Provider can map an ordered list of HTTP/HTTPS/SOCKS5 proxies (`proxy_ids`) from **Settings → Proxy Pool (`#/proxies`, `/api/proxies*`)** with automatic failover via `/api/provider-gateway/<id>`, refresh models via **Refresh Model List** (`/api/providers/<id>/refresh-models`), and hide unwanted models from `#/pool` with per-model **Ignore / Include** toggles (`ignored_models`).
- **Backend Worker Harness (`engine_policy.default_cli`):** Custom Provider entries run ONLY on **`"pi"`** or **`"maki"`** (default `"maki"`, with automatic fallback between `maki` and `pi` if only one is installed on the host). `claude` is not a selectable Backend Worker Harness. Editable **`Pi` and `Maki` binary paths** (`engine_policy.cli_paths`) live directly on **Models → Pools (`#/pool`)**. See [backends.md](backends.md).
- **Provider filters (`allowProviders` / `excludeProviders`):** Restrict eligible providers (`"agy"`, `"muse"`, `"claude"`, or any Custom Provider ID) per task on both initial pick and every relay across all pools. If no model satisfies the filter, the task fails immediately.
- **Cooldowns / benching (`~/.santawork/model-cooldowns.json`):** Models that hit rate or usage limits are temporarily benched across all pools. `candidates()` excludes benched entries unless *every* eligible entry is benched (in which case it falls back to the benched list and sets `lastPickUsedBenched = true`).

## Task Execution Modes & Modifiers

| Field / Flag | Behavior |
|---|---|
| `"type": "llm_worker"` + `"prompt"` | LLM task dispatched to a Worker CLI according to pool + provider / `default_cli`. |
| `"type": "script_only"` + `"command"` | Zero-token shell task (any task with `"command"` runs as a script even if `type` is `llm_worker`). |
| `"provider"` + `"model"` | Directly pins a model, bypassing pool selection (still subject to `allowProviders`/`excludeProviders`/`needs`; `"effort"` applies only in `pinned`). |
| `"allowProviders"` / `"excludeProviders"` | Per-task provider allow/deny list applied on initial pick and all relays. |
| `"needs": [...]` | Capability requirements: `main-checkout` (writes/builds in main checkout), `sockets` (binds listening sockets), `unity` (includes Unity `Library` in build cache even for script tasks). `main-checkout` and `sockets` **automatically exclude `muse`**. |
| `"exclusive": true` or `"<key>"` | Machine-wide mutex serialized across pipelines (`true` uses key `default`; custom keys match `[A-Za-z0-9_.-]{1,64}`). |
| `"base": "<taskId>"` | Creates the task's worktree from the **pinned final commit of `<taskId>`** (auto-adds `dependsOn`; only committed changes carry over). |
| `"dependsOn": [...]` + `"onUpstreamFailure": "run"` | DAG dependencies; default upstream failure behavior cancels downstream tasks (`cancel`). |
| `--after <pipelineId>` (or spec `"after"`) | Waits for up to 20 upstream pipelines before starting (`afterPolicy`: `completed` default, or `finished`). |
| `--resume <pipelineId>` | Resumes an existing pipeline — reuses worktrees with unfinished work (`continueWorktree`) with a bounded continuation note; cannot combine with `--task`. |
| `--parallel N` | Max concurrent tasks in the pipeline (default `4`; further bounded by machine-wide `engine_policy.cli_concurrency` per CLI). |
| `"worktree": "none"` | No git checkout/caches: runs in a private scratch directory (`SANTA_REPO` points to the main checkout). |
| `"idleTimeoutMinutes"` / `"maxDurationMinutes"` / `"maxTurns"` | Per-attempt idle watchdog timeout / task-wide wall-clock cap (across relays) / opt-in turn cap (`--max-turns` on `claude`/`maki`, `SANTA_PI_MAX_TURNS` on `pi`). |
| `"mcpServers": ["name"]` | Scoped MCP allowlist for `claude`, `pi`, and `maki` workers (private per-attempt config file; ignored on `agy`/`muse`, which use the repo's synced MCP set). |

**Relay Failover & Liveness Watchdog:** Every attempt is logged to `~/.santawork/model-attempts.jsonl`. Exceeding the idle timeout kills the attempt and relays to another model in the same pool/card with a handoff note (git state + tail output) inside the same worktree. Service/usage limits bench the model across all pools; auth/login failures skip remaining models on that dead CLI/provider rather than looping.

## JSON Spec Examples

**`fast` (urgent round-robin work):**

```json
{
  "name": "hotfixes",
  "mode": "fast",
  "tasks": [
    { "id": "fix", "title": "Fix flaky test", "type": "llm_worker", "prompt": "..." },
    { "id": "test", "title": "Run tests", "type": "script_only", "command": "npm test", "dependsOn": ["fix"] }
  ]
}
```

**`pinned` with explicit job:**

```json
{
  "name": "rca-and-land",
  "mode": "pinned",
  "job": "general",
  "tasks": [
    { "id": "rca", "title": "Root-cause the regression", "type": "llm_worker", "prompt": "...", "job": "general", "effort": "high" },
    { "id": "verify", "type": "script_only", "command": "npm test", "dependsOn": ["rca"] },
    { "id": "land", "type": "script_only", "command": "./scripts/land.sh", "dependsOn": ["verify"], "needs": ["main-checkout"], "exclusive": true }
  ]
}
```

**`pinned` with Jev auto-selection (`"jev": true` in config):**

```json
{
  "name": "auto-categorized",
  "tasks": [
    { "id": "work", "title": "Fix currency rounding in the order flow", "type": "llm_worker", "prompt": "..." }
  ]
}
```

*(No `"job"` or `"mode"` specified — defaults to `pinned`, where Jev picks the best job card from title + prompt; if Jev is disabled or unavailable, falls back to `default_job`.)*

**Mixed DAG (`fast` + `pinned` in one pipeline):**

```json
{
  "name": "feature-land",
  "tasks": [
    { "id": "scout", "type": "llm_worker", "prompt": "...", "mode": "fast" },
    { "id": "impl-api", "type": "llm_worker", "prompt": "...", "dependsOn": ["scout"], "job": "general", "effort": "high" },
    { "id": "impl-ui", "type": "llm_worker", "prompt": "...", "dependsOn": ["scout"] },
    { "id": "test", "type": "script_only", "command": "npm test", "dependsOn": ["impl-api", "impl-ui"] },
    { "id": "land", "type": "script_only", "command": "./scripts/land.sh", "dependsOn": ["test"], "needs": ["main-checkout"], "exclusive": true, "base": "impl-api" }
  ]
}
```

---

# Part 2: Session Operation Modes (Harness / Boss Modes)

Everything in this part is generated from a Single Source of Truth (SSOT): `templates/boss-policy.json` + `templates/harnesses.json`, rendered via `scripts/render-harness.cjs` (Node) and `scripts/boss_policy.py` (Python). Byte-for-byte parity between the JS and Python renderers is enforced by `tests/harness_templates.test.js`.

**Human Response Language (`response_language` in `#/settings`):** Configured in `config/santawork.json` (default **`English`**, with 12 built-in languages + `Auto` + `Custom` in **Settings `#/settings`**). Both renderers substitute `{response_language}` dynamically into Boss and Free Session prompts — there are no hardcoded forced-Thai prompts.

## Smart Boss Mode (Project Sessions — `~/projects/*` or `SANTACLAUDE_PLANS_DIR`)

Any session whose `cwd` is under a configured project root (`~/projects/*`) or where `SANTACLAUDE_PLANS_DIR` is set is classified as a **project session** (`session_kind() == "project"`) and receives the Smart Boss Mode policy (`CLAUDE.md` for Claude Code, `rules/AGENTS.md` for Antigravity/ZCode, `AGENTS.md` for Codex/Pi):

- **Direct Execution (no swarm):** Handle Q&A, read-only inspection, interactive UI/media helpers, single-task edits, or **1–4 file changes in one subsystem** directly. Keep designs minimal (YAGNI): prefer the smallest clean change over speculative abstractions, extra wrappers, or premature multi-stage pipelines.
- **Auto-Dispatch Swarm Condition:** Auto-dispatch SantaWork Swarm — without asking or waiting for `/santa run` — **only** when work genuinely benefits from parallel or isolated execution:
  1. **2+ independent parallelizable subtasks**;
  2. **Multi-stage pipelines**;
  3. **5+ file cross-subsystem refactors**;
  4. Explicit swarm requests (or when isolated worktree/background execution is needed).
- **Blocked native fan-out tools in project sessions** (defined per harness in `templates/harnesses.json`):

| Harness | Mod | Rules File | Blocked Native Fan-Out Tools |
|---|---|---|---|
| Claude Code | `mods/claude-mod` | `CLAUDE.md` | `Agent`, `Task`, `Workflow`, `mcp__terminal__run_in_terminal` |
| Antigravity | `mods/antigravity-mod` | `rules/AGENTS.md` | `swarm`, `run_workflow`, `invoke_subagent (TypeName: self on branch/share)` |
| Codex | `mods/codex-mod` | `AGENTS.md` | `spawn_agent (parallel worktree fan-out)` |
| Pi | `mods/pi-mod` | `AGENTS.md` | `subagent` |
| ZCode | `mods/zcode-mod` | `rules/AGENTS.md` | `Agent`, `Task`, `Workflow` |

- **Swarm Flow:**
  1. Write a concise spec JSON in `{plans_dir}` (`~/work/<project>-work/plans` or `SANTACLAUDE_PLANS_DIR`) with clear briefs, non-overlapping `scope`, and concrete acceptance criteria (attach `"goalId"`/`"milestoneId"` or `--goal`/`--milestone` when working on a Goal; use `script_only` for mechanical checks).
  2. Launch `node "<santa_cli>" run <spec.json> [--parallel N] [--goal <goalId> --milestone <M#>]` via the harness's shell tool (omit `--mode` unless the owner says urgent → `--mode fast`). Start `wait <pipelineId>` asynchronously (or let the Dashboard WebChat pipeline watcher wake `pi`/`maki` sessions automatically with `[Pipeline <id> finished]`), report `pipelineId` in `{response_language}`, and end the turn (no polling loops).
  3. Verify real outputs (`.worktrees/`, `<taskId>.summary.json`/`.log`, `git diff`, test output, and requested artifacts — never trust worker claims alone) and report per task in `{response_language}`: model, status, duration, relays, and remaining work.
  4. **Post-task cleanup:** After landing, remove finished task worktrees (never active/other worktrees), shut down and delete task-created simulators/emulators/containers/volumes, and delete only task-created junk/temp files in `{work_dir}`.
- **Verification Discipline (`verificationDiscipline` in `templates/boss-policy.json`):**
  - Run **only checks relevant to the actual diff, once per code revision** (build/typecheck, affected unit/integration tests, lint).
  - Skip unrelated test suites, skip rebuilds on docs-only changes, and do **not** invent extra review pipelines, SHA-256 manifests, or harness ceremonies unless explicitly requested.
  - Re-run a check **only** when relevant code changed, a check failed, or evidence is missing.
- **Continuity:** Before ending idle on multi-milestone or Agent Mail work, launch the next unblocked step if work remains; stop when waiting on a detached pipeline or after replying `done`/`blocked`. Track multi-milestone unattended work in the Project Goal ledger (`goal create|milestone|complete`, or `goal block --reason`). Run independent unblocked milestones in parallel when scopes do not contend (using lightweight isolated temp dirs/ports only when needed). Cap review/fix loops at **2 review rounds maximum** (round 2+ checks prior findings and regressions only).
- **Autonomy:** Execute local and authenticated Agent Mail orders completely without stopping for unnecessary confirmation; pick the simplest sensible default on minor choices, state the assumption in one line, and continue, asking only when requirements are genuinely ambiguous and guessing wrong would cause major wasted rework.

## Free Session Mode (Outside `~/projects/*`)

- Smart Boss routing is **off**: work directly outside configured project roots and reply in `{response_language}`.
- Renders `paragraphs.freeSession` from `templates/boss-policy.json`.

## No-Project Mode (Unbound Dashboard Chat)

- A Dashboard WebChat not bound to a project folder is **conversation-only** (`no_project=True` renders `unboundRole`, `noProject`, `autonomy`, and `missionControl`). Never create specs or worktrees there.
- To run swarm tasks for a project, `cd` into that project's folder first.
- `no_project` and `free_session` are **mutually exclusive** in both the JS and Python renderers.

## Swarm Worker Mode (`SANTA_SWARM=1`)

- Headless workers spawned by `dagRunner` inside an isolated task worktree receive `SANTA_SWARM=1` (`swarmEnv` in `mods/claude-mod/src/memory/memoryContext.ts`). **Smart Boss Mode policy and boss tool guards are completely bypassed.**
- **Attribution env vars:** `SANTA_PARENT_SESSION`, `SANTA_TASK_ID`, `SANTA_RUN_ID`, `SANTA_ROLE`, `SANTA_PIPELINE_ID`, and `SANTA_PROJECT` identify the worker in telemetry (`piWorkerExtension.ts`, `makiWorkerPlugin.lua`) and Agent Mail.
- **Worker safety & verification rules (injected by `dagRunner.ts`):**
  - Never kill processes by name/pattern (`pkill`/`killall`/`pgrep|kill`) on the shared host — kill only own PIDs (`$!`) or use `timeout`.
  - Never run `git branch -D`, `git worktree prune/remove`, edit `.git/`, or `rm -rf` outside the task worktree/scratch; if the worktree breaks, fail and stop.
  - **Worker Verification Discipline (`WORKER_VERIFICATION_DISCIPLINE`):** Every worker prompt enforces single-pass checks relevant to the diff (skipping rebuilds on docs-only changes and re-running only when relevant code changed, a check failed, or evidence is missing).

## Human Escape Hatch (`~/.santawork/boss-mode-off`)

- Creating `~/.santawork/boss-mode-off` (or legacy `~/.santaclaude/boss-mode-off`) **immediately disables Smart Boss Mode policy and tool guards across all 5 harnesses** (`boss_bypassed()` in `scripts/boss_policy.py` and `bossBypassed()` in `scripts/render-harness.cjs` return `true` and render an empty string).
- Delete the file to re-enable Smart Boss Mode.

## Multi-Harness Parity & Mode Summary

All 5 Boss Harnesses (`claude-mod`, `antigravity-mod`, `codex-mod`, `pi-mod`, `zcode-mod`) share the exact same policy sections, session-kind rules, `response_language` support, plans-dir resolution, bypass semantics, and verification discipline from `templates/boss-policy.json` and `templates/harnesses.json`.

| Mode | Trigger | Smart Boss Routing | Scope |
|---|---|---|---|
| **Smart Boss** | `cwd` in `~/projects/*` or `SANTACLAUDE_PLANS_DIR` set | Enabled (direct 1–4 files in one subsystem / auto-swarm for parallel, multi-stage, or 5+ file cross-subsystem work) | Bound project |
| **Free Session** | `cwd` outside `~/projects/*` | Off | Outside `~/projects/*` |
| **No-Project** | Dashboard WebChat without bound project | Conversation-only (`noProject` active) | Must `cd` into project before swarm |
| **Swarm Worker** | `SANTA_SWARM=1` (spawned by `dagRunner`) | Bypassed (worker safety + verification discipline active) | Task worktree / scratch only |
| **Escape Hatch** | `~/.santawork/boss-mode-off` exists | Bypassed across all 5 harnesses | Unrestricted |

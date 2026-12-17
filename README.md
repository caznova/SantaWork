# SantaWork

> 🌐 **Language:** **English** | [ภาษาไทย](README.th.md)

**SantaWork** is built for developers who use multiple AI model providers and coding CLIs — such as **Claude**, **Codex**, **Antigravity (`agy`)**, **Muse**, and custom API providers — and want to match each task to the most suitable model while distributing or randomly drawing runs across customizable model pools (`fast` rotation and `pinned` job cards).

- **Automatic Cross-Provider Model Switching & Smart Routing:** If a model hits a rate/quota limit or errors out mid-run, SantaWork automatically switches over to another provider's model in the pool so work keeps moving. An optional **Jev Auto-Picker** (`jev-1.13-free`, free by default) also classifies each task and routes it to the right specialized job card automatically.
- **Parallel Isolated Git Worktrees & Unattended Project Goals:** Fan out sub-tasks across multiple models simultaneously in isolated Git worktrees without touching your active working tree, backed by a **Project Goal** watchdog that keeps advancing multi-milestone work unattended (e.g., overnight on a home lab) through 100% completion.
- **Home Lab + Work Laptop Multi-Machine Workflow:** Seamlessly hand off tasks back and forth across two or more machines — such as an always-on home computer lab paired with a portable laptop:
  - **Unified Central Knowledge on the Master Node:** Built-in **Skill-Resolver**, **Memory** (with Knowledge Gate), and **Hybrid Code-Index** (structural + semantic search) run on the elected **Master** machine so every connected machine shares the exact same knowledge base.
  - **Offline-Resilient Agent Mail:** Machines coordinate through **Agent Mail** with durable store-and-forward queues and delivery receipts, allowing work and replies to resume automatically even if a machine powers down or goes offline and boots back up later.
- **All-in-One Native CPU App & Remote Web Access:** Runs entirely on CPU inside a single native desktop tray app (zero Docker, zero Qdrant, zero Ollama, zero GPU required) with built-in **Tailscale Funnel** and **Cloudflare Tunnel** support so you can monitor and steer your lab from any browser or phone anywhere.

Inside SantaWork, a **Boss** session plans work, dispatches a dependency graph (DAG) of tasks to workers, and supervises everything through **Mission Control** (`http://127.0.0.1:19898`, `SANTAWORK_PORT=19898`). The Boss harness and the worker execution layer are independent choices — SantaWork dispatches each task according to how that model is provided:

- **API-based models (Custom Providers — e.g., OpenRouter, DeepSeek, Together, or any OpenAI/Anthropic-compatible endpoint):** SantaWork runs **`pi`** or **`maki`** as the worker harness (`engine_policy.default_cli`) to drive the API model, wiring up the endpoint, Proxy Pool failover route, and task-scoped tools automatically.
- **CLI-based models (`agy`, `muse`, `claude` subscription):** SantaWork **wraps and invokes that native CLI executable directly** to dispatch, stream, and supervise the task in its isolated Git worktree without going through `pi` or `maki`.

Runtime data lives in `~/.santawork/` (`SANTAWORK_HOME`), and live configuration lives in `config/santawork.json` (gitignored; automatically seeded from `config/santawork-default.json`).

## Screenshots — Key Highlights

### 1. Multi-Provider Parallel Swarm & Cross-Provider Failover (`#/swarm`)
Fan out DAG tasks across CLI-based models (`claude`, `agy`, `muse`) and API-based models (`openrouter` via `maki`, `deepseek` via `pi`) simultaneously in isolated Git worktrees:

![Live Ops Swarm — Parallel Multi-Provider DAG Execution](docs/images/live-ops-swarm.png)

### 2. Model Pools, Provider Color Strips & `Pi` / `Maki` API Harness (`#/pool`)
Configure `fast` weighted rotation and `pinned` job cards with color-coded provider strips, automatic usage-limit benching, and editable `Pi` / `Maki` binary paths for API-based models:

![Model Pools — Fast Rotation, Pinned Job Cards & Pi/Maki Harness](docs/images/model-pools.png)

### 3. Custom API Providers, Proxy Pool Failover & Model Ignore Filter (`#/providers`)
Connect any OpenAI/Anthropic-compatible API provider, map ordered HTTP/HTTPS/SOCKS5 proxies for automatic failover, refresh model lists, and ignore unwanted models so they stay hidden from Pools:

![Custom Providers — Proxy Failover Mapping & Model Visibility Filter](docs/images/custom-providers.png)

### 4. Multi-Machine Network & Shared Master CPU Knowledge (`#/network`)
Pair an always-on home lab (**Master** hosting shared CPU Skill-Resolver, Memory + Knowledge Gate, and Hybrid Code-Index) with a work laptop and remote devboxes so every machine shares one unified knowledge base:

![SantaWork Network — Master Election & Multi-Machine Pairing](docs/images/network-master.png)

### 5. Offline-Resilient Cross-Machine Agent Mail & `Default Pinned` (`#/agents`)
Hand off work seamlessly between machines (e.g., from a laptop before closing the lid to an always-on home lab) with durable store-and-forward queues, delivery receipts, and **`Default Pinned`** job card routing:

![Agents & Mail — Store-and-Forward Cross-Machine Handoffs](docs/images/agents-mail.png)

### 6. Mod Connect URLs, Response Language, Auto-Tunnel & Free Jev Config (`#/settings`)
Copy 1-click Mod Connect URLs, pick any human response language, expose Mission Control remotely via **Tailscale Funnel** or **Cloudflare Tunnel**, configure **`jev-1.13-free`**, and manage built-in Code-Index watched folders:

![Settings — Mod Connect URLs, Auto-Tunnel, Jev & Watched Folders](docs/images/settings-jev-tunnel.png)

## Installation

Run commands from the repository root. Install Git, Node.js with npm, Python 3, and the CLIs you intend to use. On macOS the build also calls `/usr/bin/clang` for the process ownership helper. Build the shared TypeScript core once, regardless of harness:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
(cd mods/claude-mod && npm ci && npm run build)
```

### Built-in ONNX Model (Downloaded from Hugging Face)

SantaWork uses **one shared built-in ONNX embedding model** on CPU (`dashboard/central/cpu_embedder.py`) to power all three semantic Central Services (**Worker-Memory + Knowledge Gate**, **Skill-Resolver**, and **Hybrid Code-Index**). To keep the Git repository lightweight, model weights are not committed to Git — they are **automatically downloaded from Hugging Face Hub** (`huggingface_hub`, public repository, no login or token required) on first use and cached permanently on disk:

| Property | Details |
|---|---|
| **Hugging Face Repository** | [`Xenova/multilingual-e5-small`](https://huggingface.co/Xenova/multilingual-e5-small) (override via `SANTAWORK_EMBED_MODEL`) |
| **Downloaded Files & Size** | `onnx/model_quantized.onnx` (~113 MB INT8 quantized graph; falls back to `onnx/model.onnx`) + `tokenizer.json` (~16 MB) — **~129 MB total** |
| **Embedding Dimensions & Spec** | `384`-dim multilingual E5 vectors (`query: ` / `passage: ` asymmetric prefixes, attention-mask mean pooling + L2 normalization; supports English, Thai, multilingual prose, and source code) |
| **Execution Engine** | `onnxruntime` strictly on CPU (`CPUExecutionProvider`, zero GPU/CUDA/Metal) + `tokenizers` |
| **Local Cache Path** | `~/.santawork/models/multilingual-e5-small/` (override via `SANTAWORK_MODELS_DIR` for offline/pre-staged installs) |
| **Network Follower Behavior** | Machines connected as **Followers** in **SantaWork Network (`#/network`)** delegate Central Service embeddings to the **Master** machine (`unload()`ing local RAM) and do not need to load or run the ONNX model locally |

To pre-download the ONNX model during installation (for example, before taking a laptop offline):

```sh
.venv/bin/python -c "from dashboard.central.cpu_embedder import CpuEmbedder; CpuEmbedder().ensure_loaded()"
```

### Five Boss harnesses

| Boss | Launch or install |
|---|---|
| Claude Code | `claude --plugin-dir "$PWD/mods/claude-mod"` |
| Antigravity | `./mods/antigravity-mod/scripts/install-plugin.sh` |
| Codex | `./mods/codex-mod/scripts/install-plugin.sh` |
| Pi | `./mods/pi-mod/scripts/install-plugin.sh` |
| ZCode | `./mods/zcode-mod/scripts/install-plugin.sh` |

The single source of truth is `templates/`: `harnesses.json` defines profiles, `boss-policy.json` defines shared policy, `commands/` and `skills/` supply templates, and `roleBandState.mjs` supplies shared role logic. `node scripts/render-harness.cjs` renders the harness bundles under `mods/`; `scripts/boss_policy.py` is the Python counterpart for rendering policy prompts. Edit the sources rather than generated commands or skills.

## Native desktop apps & automatic remote tunnels

Mission Control is the web UI for the background SantaWork server (`http://127.0.0.1:19898`, override with `SANTAWORK_PORT=19898`). From the activated environment, run `python3 dashboard/server.py` and open `http://127.0.0.1:19898` in a browser, or launch a desktop shell:

- **macOS (native AppKit + `WKWebView`):** run `./apps/macos/build-app.sh` and open `apps/macos/dist/SantaWork.app`. Ships with the macOS rounded-squircle gift-factory icon, menu-bar tray icon, hide-to-tray on window close (the background server stays running until **Quit SantaWork**), full `⌘C`/`⌘V` clipboard support, and a toolbar **Copy Mod Connect URL** button.
- **Cross-platform desktop shells (macOS / Windows / Linux):** `apps/desktop/` (`pywebview` + `pystray`) and `apps/tauri/` (Tauri v2 native bundles, built in CI by `apps/ci/build-desktop.yml`). See [apps/desktop/README.md](apps/desktop/README.md).

For remote browser and mobile access (no separate mobile client app or client certificates required), open **Settings (`#/settings`)** to configure built-in **Automatic Remote Tunnels**:

- **Tailscale Funnel** — with automatic account login URL binding.
- **Cloudflare Tunnel (`cloudflared`)** — supports instant Quick Tunnels (`*.trycloudflare.com`), Cloudflare account login, or a Zero-Trust tunnel token (plus 1-click `cloudflared` install).

Open the active HTTPS tunnel URL in any remote or mobile browser and sign in with `access_token` from `~/.santawork/server-auth.json` (`require_token_remote` stays enabled). Never put tokens in URLs or Git.

### Mission Control (100% English UI — 7 Workspaces / 14 Tabs)

| # | Workspace | Tabs & Routes | Purpose |
|---|---|---|---|
| 1 | **Now** | `#/overview` | Active work, stalled tasks, and items awaiting operator attention. |
| 2 | **Chat** | `#/chat` | WebChat sessions on `pi` or `maki` with attachments, effort control, and Boss context. |
| 3 | **Runs** | `#/swarm` (Live Ops), `#/pipelines` (Pipelines), `#/agents` (Agents & Mail) | Live worker telemetry, daily DAG history/relays, cross-host Agent Mail, and the **`Default Pinned`** card selector (`POST /api/pools/default-pinned`). |
| 4 | **Models** | `#/pool` (Pools), `#/providers` (Custom Providers) | `fast` & `pinned` pool editor, `pi`/`maki` backend harness & editable binary paths, provider color strips, model refresh, and per-model Ignore/Include toggles. |
| 5 | **Network** | `#/network` | Multi-machine pairing (`/api/network/*`; renamed from `Mesh`, `#/mesh` alias supported) and dynamic Master election for shared Central CPU services. |
| 6 | **Settings** | `#/settings` (General & Services), `#/proxies` (**Proxy Pool**) | 1-click Mod Connect URLs, `response_language` dropdown, Automatic Remote Tunnels, Jev Auto-Picker, Code Index watched roots, Memory Reorganizer schedule, and centralized HTTP/HTTPS/SOCKS5 **Proxy Pool**. |
| 7 | **Brain** | `#/knowledge` (Gate), `#/memory` (Memory), `#/skills` (Skills), `#/codeindex` (Index) | Built-in CPU Knowledge Gate queue, Worker-Memory & Reorganizer, clean opt-in Central Skills (**Clear Inject Stats** & **Clear Central Skills**), and Code Index search/watchers. |

### Mod connection URLs & human response language

Mods resolve the SantaWork dashboard connection via `SANTAWORK_DASHBOARD_URL` (or `SANTAWORK_SERVER_URL` / `SANTAWORK_AUTH_TOKEN`), `~/.santawork/mod-connection.json`, `<mod>/config/mod-connection.json`, `~/.santawork/mods/<mod>.json`, and `mods/<mod>/santawork.config.json` (default `http://127.0.0.1:19898`). Copy the local or active remote Mod Connect URL in one click from **Settings (`#/settings`)** or the macOS app toolbar.

For installer-backed mods, run `./mods/<mod>/scripts/install-plugin.sh --url <url> --token <tok>`, or inspect and update connections via `node mods/claude-mod/dist/index.js mod-config [--mod <mod> --url <url> --token <tok>]`. See [connection precedence](mods/README.md#per-mod-connection-config).

In **Settings (`#/settings`)**, the **Human Response Language** (`response_language` in `config/santawork.json`) defaults to **`English`** and offers 12 built-in languages, `Auto`, or a `Custom` language — Boss and worker prompts carry `{response_language}` dynamically with no hardcoded forced-Thai prompts.

## Model pools, Custom Providers, Proxy Pool & Jev

SantaWork runs only **two pools** — **`fast`** and **`pinned`** (there is no `normal` / `shared_pool` mode and zero external router dependency):

- **Two worker execution paths (CLI wrapper vs. `pi`/`maki` API harness):**
  - **CLI-based models (`agy`, `muse`, `claude` subscription):** SantaWork **wraps and invokes that native CLI directly** using your signed-in subscription on the worker host. The clean default **`fast`** rotation is `agy/gemini-4-hydrogen`, `claude/sonnet`, `muse/muse-wonder-1.0`, and the default **`pinned`** pool ships with a single `general` card (`agy/gemini-4-carbon`, `claude/opus`, `claude/sonnet`, `muse/muse-wonder-1.0`).
  - **API-based models (Custom Providers):** SantaWork uses **`pi`** or **`maki`** (default `maki`, configured via `engine_policy.default_cli`) as the worker harness to run API models — `claude` is a native CLI subscription provider, not a harness for third-party APIs. Editable **`Pi` and `Maki` binary paths** (`engine_policy.cli_paths`) live directly on **Models → Pools (`#/pool`)**.
- **Provider & CLI Color Strips (`--prov-color`):** visually distinguish `agy`, `muse`, `claude` (Claude subscription model list), and each Custom Provider across **Models → Pools (`#/pool`)** and **Models → Custom Providers (`#/providers`)**.
- **Settings → Proxy Pool (`#/proxies`, `/api/proxies*`) & Custom Providers (`#/providers`):** define centralized HTTP, HTTPS, and SOCKS5 proxies in **Proxy Pool**. In **Custom Providers**, enter the provider ID, base URL, API key, and format (`openai-completions`, `openai-responses`, or `anthropic-messages`), map an ordered list of proxies (`proxy_ids`) for automatic failover (routed through `/api/provider-gateway/<id>`), click **Refresh Model List** (`/api/providers/<id>/refresh-models`), and use per-model **Ignore / Include** toggles (`ignored_models`) to hide unwanted models from `#/pool`.
- **`Default Pinned` (`POST /api/pools/default-pinned`):** configured on **Runs → Agents & Mail (`#/agents`)** (stored in `mode_routes.pinned.default_boss`), selecting which pinned card spawns Agent Mail Boss sessions.

| Pool | How `modelRouter.ts` picks a model | Effort |
|---|---|---|
| `fast` | Round-robin through `mode_routes.fast.rotation` | `mode_routes.fast.effort` (`low` \| `medium` \| `high`, seeded as `medium`) |
| `pinned` | Uniform random draw within a job card in `mode_routes.pinned.cards`, avoiding models with recent failures across tasks and pipelines (always enabled; also supplies **`Default Pinned`** on `#/agents`) | Task or spec `"effort"`, default `medium` |

**Pinned fixes the job card, not a single model.** With Jev off, the job resolves from `task.job` → `spec.job` → `mode_routes.pinned.default_job`. With Jev on (`mode_routes.pinned.jev: true`), the **Jev Auto-Picker** (configured in **Settings `#/settings`**, `/api/jev`) classifies the task from its title, first 500 prompt characters, and optional job hint. Jev defaults to **`OpenCode Free — jev-1.13-free`** (`https://opencode.ai/zen/v1/systemone`, `Authorization: Bearer public` or custom key, model `jev-1.13-free`), with presets for **TypeSafe Cloud**, **Vercel AI Gateway**, or **Custom URL**, optional proxy failover (`jev.proxy_ids`), and a **Test Jev** button. If Jev is unavailable, routing falls back seamlessly to the manual job order. Relays stay inside the selected card using untried models.

## Commands

Use the Boss command or its harness-specific skill. The following examples use `/santa` notation:

```text
/santa status
/santa pool
/santa rotate [fast]
/santa run <spec.json> [--mode fast|pinned] [--parallel N] [--after <pipelineId>] [--resume <pipelineId>]
/santa run --task "<prompt>"
/santa cancel <pipelineId> [--task <taskId>] --reason "<text>"
node mods/claude-mod/dist/index.js wait <pipelineId> [<pipelineId> ...]
```

- `status` reports swarm activity; `pool` lists enabled pools, cards, and Jev settings. Only `fast` has a next turn to skip with `rotate`.
- `run` accepts a task graph or a single prompt. Use `needs` for capability constraints (`main-checkout`, `sockets`, `unity`), `base` to start from an upstream task's commit, and `provider` plus `model` to pin a specific model. `pinned` is always enabled; when `fast` is disabled, `fast` requests remap to `pinned`.
- `--after` waits for an upstream pipeline; `--resume` reuses unfinished worktrees in a new pipeline. `cancel` stops work without relay. Run `wait` in a terminal to block until completion without modifying pipeline state.

## How workers execute tasks

- **Speed-first execution:** `script_only` tasks run a shell command with zero LLM tokens. The runner creates instant Git worktrees for isolated tasks, and pre-message hooks can inject bounded `git status` / `git diff` context.
- **Relay failover and liveness watchdog:** the watchdog detects silent workers. On a recoverable failure or stall, the runner launches another eligible model in the same worktree with a handoff containing Git state and recent output. If no candidate remains, the task fails.
- **Token economy:** just-in-time (JIT) skill resolution injects only matched instructions instead of loading an entire skill library, while Knowledge Gate separates unreviewed proposals from approved context.

## Verification discipline

`verificationDiscipline` in `templates/boss-policy.json` and `WORKER_VERIFICATION_DISCIPLINE` in `dagRunner.ts` prescribe **running only checks relevant to the actual diff, once per code revision** (build/typecheck, affected unit/integration tests, lint). Unrelated test suites are skipped, docs-only changes skip rebuilds, and extra review pipelines, SHA-256 manifests, or harness ceremonies are never invented unless explicitly requested. Re-run a check only when:

1. Relevant code changed.
2. A check failed or evidence is missing.

## Built-in CPU Central Services & clean Central Skills

All Central Services run **100% built-in on CPU** inside the SantaWork server process (`dashboard/central/`, backed by SQLite databases under `~/.santawork/central/*.db`, using ONNX Runtime `CPUExecutionProvider` with `Xenova/multilingual-e5-small` downloaded on first use) — **zero external `launchd` `.plist` daemons, zero GPU requirement, and zero Telegram notifications**:

- **Worker-Memory, Knowledge Gate & Memory Reorganizer:** store project knowledge and screen proposals in **Brain → Gate (`#/knowledge`)** and **Brain → Memory (`#/memory`)**. Run **Reorganize Memory** for a dry-run preview before applying, or schedule automatic runs and restore snapshots in **Settings (`#/settings`)**.
- **Clean Central Skill-Resolver (`#/skills`):** starts completely empty (`0` skills, `0` injected stats) with opt-in sync only. **Brain → Skills (`#/skills`)** provides one-click **Clear Inject Stats** and **Clear Central Skills** actions.
- **Code-Index + Folder Watcher (`#/codeindex`):** indexes symbols and code in-process. Add watched roots in **Brain → Index (`#/codeindex`)** or configure auto-watch roots in **Settings (`#/settings`)**.

## Config reload semantics

The live `config/santawork.json` is ignored by Git and seeded from `config/santawork-default.json` when missing. Edit settings in Mission Control or update the local file directly:

| Setting | When changes take effect |
|---|---|
| `mode_routes.*`, `custom_providers`, `proxy_pool`, `jev`, `response_language` | `ModelRouter` and server handlers detect changed file modification time on subsequent picks, relays, and turns. |
| `engine_policy.default_cli`, `engine_policy.cli_paths`, `engine_policy.cli_concurrency`, `engine_policy.build_cache` | Read on use; changing the CLI or binary path does not migrate already-running worker attempts. |
| `engine_policy.step_timeout_seconds` | Read at runner startup. Start a new `/santa run` to apply a new timeout. |

The pool editor saves atomically and checks the loaded file hash. **409 Conflict** means the file changed on disk since it was loaded; copy your edits, reload, and reapply them.

## SantaWork Network & dynamic Master election

1. In **Network (`#/network`)** (backed by `/api/network/*`), initialize the first machine with an address reachable by peer hosts. Create an **Invite Token** and share it privately.
2. On peer machines, join using the Master URL and Invite Token. Pairing provisions Agent Mail and shared Central Services automatically. (The invite token is distinct from the WebView `access_token`.)
3. To change which machine hosts the shared CPU Central Services, promote a new **Master** in **Network (`#/network`)** or via the CLI (`node mods/claude-mod/dist/index.js network set-master <node_id>`, or legacy `mesh` alias; list nodes with `network peers`). Peers forward Central Service calls to the elected Master while folder watchers continue reading local checkouts.

## Testing

After building the core, run the checks relevant to your change:

```sh
(cd mods/claude-mod && npm test)
node --test tests/*.test.js
.venv/bin/python -m pytest tests/ -q
node scripts/render-harness.cjs --check
node mods/antigravity-mod/test/test_adapter.cjs
node mods/codex-mod/test/test_adapter.cjs
node mods/pi-mod/test/test_adapter.cjs
node mods/zcode-mod/test/test_adapter.cjs
```

## Project structure

```text
SantaWork/
├── apps/
│   ├── ci/
│   ├── desktop/
│   ├── macos/
│   └── tauri/
├── .claude-plugin/
├── blueprint/
├── config/
├── dashboard/
│   ├── central/
│   ├── server.py
│   └── v2/
│       └── static/tabs/
├── docs/
│   ├── images/
│   └── th/
├── mods/
│   ├── antigravity-mod/
│   ├── claude-mod/src/supervisor/
│   ├── codex-mod/
│   ├── pi-mod/
│   └── zcode-mod/
├── scripts/
├── services/
│   ├── code-index/
│   ├── skill-resolver/
│   └── worker-memory/
├── templates/
│   ├── commands/
│   └── skills/
└── tests/
```

## Documentation index

The [Thai edition](README.th.md) links to the corresponding Thai guides under `docs/th/`.

- [Boss harnesses](mods/README.md)
- [Claude Code](mods/claude-mod/README.md)
- [Antigravity](mods/antigravity-mod/README.md)
- [Codex](mods/codex-mod/README.md)
- [Pi](mods/pi-mod/README.md)
- [ZCode](mods/zcode-mod/README.md)
- [Desktop apps (macOS, Windows, Linux)](apps/desktop/README.md)
- [Session and pool modes](docs/modes.md)
- [Worker backends](docs/backends.md)
- [Agent mail](docs/agent-bus.md)
- [Worker subagents](docs/worker-subagents.md)
- [Knowledge Gate design](docs/knowledge-gate-design.md)
- [Mission Control](dashboard/v2/README.md)
- [Architecture Blueprint](blueprint/DESIGN.md)
- [Central services](services/README.md)
- [Code Index](services/code-index/README.md)

## License

Released under the [MIT License](LICENSE).

# SantaWork Central Services (`services/` & Built-in CPU Engine)

> 🌐 **Language:** **English** | [ภาษาไทย](../docs/th/services.md)

## Production Architecture vs. Reference Implementations

In production **SantaWork**, all Central Services run **built-in and in-process on CPU** inside the main [SantaWork server](../README.md) on port `19898` (`http://127.0.0.1:19898`, `SANTAWORK_PORT=19898`) via [`dashboard/central/`](../dashboard/central/router.py), backed by SQLite + CPU ONNX embeddings under `~/.santawork/central/*.db` (`SANTAWORK_HOME`):

- **Zero `launchd` `.plist` daemons** — the Code-Index folder watcher (`dashboard/central/codeindex_watcher.py`) and Memory Reorganizer (`dashboard/central/memory_reorganizer.py`) run as clean in-process background threads inside SantaWork.
- **Zero external infrastructure** — no GPU, no external Qdrant or Ollama daemon, no `9router`, no `mTLS` sidecars, and **zero Telegram alert hooks**.
- **Reference / standalone Python packages (`services/*`)** — the subdirectories under `services/` (`services/worker-memory/`, `services/skill-resolver/`, `services/code-index/`) remain in the repository as **reference/standalone Python implementations** of the underlying service contracts and protocols. You do **not** deploy or register `services/*` separately to run SantaWork.

Install the root `requirements.txt` in the server's Python environment. On first semantic query or indexing pass, the [CPU embedder](../dashboard/central/cpu_embedder.py) downloads `onnx-community/embeddinggemma-300m-ONNX` (`768` dims, INT8 quantized), caches it locally, and runs ONNX Runtime with `CPUExecutionProvider` (see the [cross-lingual & Thai benchmark table in README.md](../README.md#cross-lingual--thai-retrieval-benchmark-cpu-onnx-int8-on-production-corpus)).

## Built-in Central Service Routes (`http://127.0.0.1:19898`)

All built-in services mount under `/api/central/<service>/<subpath>` on port `19898`. The examples below are `POST` routes relative to `/api/central/`:

| Service | Built-in CPU Module (`dashboard/central/`) | Storage (`~/.santawork/central/`) | Purpose | Example Route |
|---|---|---|---|---|
| **Worker-Memory + Knowledge Gate** | `builtin_memory.py` + `memory_reorganizer.py` | `memory.db` | Recall curated project/shared memories; screen & review proposed memories/skills; periodic deduplication & reorganization | `worker-memory/v1/santa/recall`, `worker-memory/v1/knowledge/proposals` |
| **Skill-Resolver** | `builtin_skills.py` | `skills.db` | Just-in-Time (JIT) semantic skill selection for tasks (starts completely clean with `0` skills) | `skill-resolver/rpc` |
| **Code-Index + Watcher** | `builtin_codeindex.py` + `codeindex_watcher.py` | `codeindex.db` | Structural, symbol, and semantic code search with live in-process project folder watching | `code-index/api/v1/search`, `code-index/api/v1/watchers/add` |

## Clean Central Skills, Memory Reorganization & Watched Folders

- **Clean Central Skills (`#/skills`)**: Central Skills starts completely clean (**`0` skills, `0` inject stats**) with **no automatic background push** of host harness skills. Syncing skills into Central Skills is strictly opt-in via `/santa-sync` (or `/santaclaude:sync` / `$santa-sync`) or **Brain → Skills (`#/skills`)**, which also provides one-click **Clear Inject Stats** and **Clear Central Skills** actions.
- **Memory Reorganizer (`#/memory` & `#/settings`)**: **Brain → Memory → Reorganize Memory** previews deduplication/consolidation changes across scopes (`POST /api/svc/memory/reorganize` with `{"apply":false}`), while **Apply Reorganize** executes a fresh plan after taking a restorable snapshot (`{"apply":true}`). Configure similarity thresholds, automatic in-process scheduling, or snapshot restores in **Settings (`#/settings`)**.
- **In-Process Code-Index Watcher (`#/index` & `#/settings`)**: **Brain → Index → + Add Watched Folder** watches a repository path on the server machine directly in-process (zero `launchd` `.plist`). View file counts and sync timestamps, click **Sync now** to force a scan, or **Remove** to stop watching without deleting indexed data. Active Boss sessions can also register their checkout via `/santa-index` (`scripts/ensure-project-watcher.py`), or enable Auto-Add and scan roots in **Settings (`#/settings`)**.

## Mod Connections, Worker Pools & SantaWork Network (`#/network`)

- **Mod Connection Config (`mod-connection.json`)**: Every [Boss mod](../mods/README.md#per-mod-connection-config-mod-connectionjson--mod-config) (`antigravity-mod`, `claude-mod`, `codex-mod`, `pi-mod`, `zcode-mod`) reads `<mod>/config/mod-connection.json` / `mods/<mod>/santawork.config.json` (overridable via `~/.santawork/mods/<mod>.json`, `~/.santawork/mod-connection.json`, or `SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL`) to connect to local (`http://127.0.0.1:19898`), LAN, or remote Tailscale Funnel / Cloudflare Tunnel Mission Control URLs. Copy the connection URL in 1 click from **Settings (`#/settings`)** or the macOS app toolbar.
- **Pools, Backend CLIs & Jev (`config/santawork.json`, template `config/santawork-default.json`)**: Worker dispatch is independent of the Boss mod. Swarm routing uses **`fast`** (defaults to `agy`, `muse`, and `claude` subscription models) and **`pinned`** (defaults to `general`; **`Default Pinned`** lives in **Runs → Agents & Mail `#/agents`**), with **Jev Auto-Picker** in `#/settings` (`/api/jev`) defaulting to **`OpenCode Free — jev-1.13-free`** (`https://opencode.ai/zen/v1/systemone`). Native subscription entries run on `agy`, `muse`, or `claude`; Custom Providers (`#/providers`, routed through **Settings → Proxy Pool `#/proxies`**) run ONLY on **`pi`** or **`maki`** (`engine_policy.default_cli`, editable binary paths in `#/pool`).
- **SantaWork Network (`#/network`, `/api/network/*`)**: Connect multiple machines using an Invite Token in **SantaWork Network (`#/network`)** to share Agent Mail and Central CPU Services. Follower nodes automatically unload their local CPU embedder (freeing RAM) and forward `/api/central/*` calls to the elected **Master**, while folder watching remains local to the machine that owns the files. Elect a different Master at any time from `#/network`.

# Code-Index Service (`services/code-index/` — Standalone Reference Implementation)

> 🌐 **Language:** **English** | [ภาษาไทย](../../docs/th/services-code-index.md)

> [!IMPORTANT]
> **Production SantaWork runs Code-Index built-in on CPU (`dashboard/central/`):**
> In SantaWork v2, Code-Index (`dashboard/central/builtin_codeindex.py`) and its live folder watcher (`dashboard/central/codeindex_watcher.py`) run **in-process on CPU** inside the main SantaWork server on port `19898` (`http://127.0.0.1:19898/api/central/code-index/*`), storing SQLite + ONNX CPU vector indexes in `~/.santawork/central/codeindex.db` (`SANTAWORK_HOME`).
>
> Production SantaWork requires **zero `launchd` `.plist` daemons**, **zero external Qdrant or Ollama processes**, **zero `9router`**, and **zero Telegram alerts**. Projects are registered directly via **Brain → Index (`#/index`)**, `/santa-index` (`scripts/ensure-project-watcher.py`), or Auto-Add in **Settings (`#/settings`)**, and shared across machines via **SantaWork Network (`#/network`, `/api/network/*`)** Master election.
>
> The `services/code-index/` directory documented below is preserved as the **reference / standalone Python implementation** of the Code-Index sync, search, MCP, and generation-janitor protocols.

---

## Standalone Reference Overview

As a standalone Python service, `services/code-index` indexes synchronized project mirrors, embeds chunks into vector generations, and serves structural, semantic, and hybrid search over them:

- **Application server**: lives in `app/`, started by `bin/run-server.sh`, and configured via `etc/server.json` (bind port, vector store URL, project → collection map, `secrets_file`).
- **Sync protocol (`/sync/begin`, `/sync/files`, `/sync/commit`)**: the sync client (superseded in SantaWork v2 by built-in [`dashboard/central/codeindex_watcher.py`](../../dashboard/central/codeindex_watcher.py)) uploads a file manifest and batched contents into a staged generation. Until `/sync/commit` publishes the new head, queries continue reading the previous committed generation (never partial edits).
- **Health & query endpoints**:
  - `GET /health` — liveness check.
  - `POST /api/v1/search` — structural, semantic, or hybrid search (`auto` query routing by default). If the semantic backend is unavailable during hybrid search, the service returns structural matches alongside `semantic_error`; inspect `generation` vs. `semantic_generation` to check index freshness.
  - `POST /mcp` — JSON-RPC tools (`list_projects`, search, symbol definitions/references/hover) for the Core CLI (`node mods/claude-mod/dist/index.js code-index ...`).
- **Optional LSP integration**: `bin/run-server.sh` sets `CODEINDEX_LSP_CONFIG` to [`etc/lsp-operator.json`](etc/lsp-operator.json) for definitions, references, hover, and warm-up status.
- **Standalone storage config**: [`etc/server.json`](etc/server.json) and [`etc/qdrant.yaml`](etc/qdrant.yaml) document the standalone vector/embedding backend settings when running outside SantaWork's built-in CPU engine. Committed admin utilities (`purge_stale_generations.py`, `janitor.py`) live in `app/` next to `app.py`.

## Standalone Generation Housekeeping (`app/janitor.py`)

In SantaWork's built-in CPU engine (`dashboard/central/builtin_codeindex.py`), stale file chunks are replaced automatically in SQLite (`~/.santawork/central/codeindex.db`) with **no `launchd` `.plist` jobs and no external alerting daemons**.

When operating the standalone reference server in `services/code-index/app/`, `app/janitor.py` provides an on-demand CLI housekeeping script (protected by an `flock` on `var/janitor/janitor.lock`) that performs:

1. **Stale generation purge (`POST /api/v1/admin/purge_stale`, `dry_run=false`)**:
   - Reuses the admin client in `app/purge_stale_generations.py` rather than mutating vector storage directly, recording kept vs. deleted generations and stale point counts into `var/janitor/status.json`.
   - Resolves the target URL from explicit `--url`, `$CODEINDEX_URL`, or `bin/run-server.sh` (`CODEINDEX_HOST` / `CODEINDEX_PORT`), falling back to `etc/server.json`.
   - Validates the HTTP 200 response schema (`dry_run: false` and a non-empty `projects` array). Only `semantic head unknown (never published)` on an unpublished project is treated as an expected warning; any unreadable head, state mismatch, or partial delete records `ok=false` and exits non-zero without destructive retries.
   - If the HTTP client times out (`--purge-timeout`, default 300 s) while the server is still deleting, `janitor.py` polls read-only `dry_run` checks (`--verify-polls`, `--poll-interval`, `--poll-timeout`) instead of issuing concurrent purges.
   - **Token hygiene**: reads `admin_token` from `secrets_file` (or `--token-file` / `--secrets-file`), validates printable ASCII, and scrubs token values from any error output.
2. **Optional standalone log rotation**:
   - When standalone embedding logs exceed `--cap-mb` (default 50 MB), archives the latest `--tail-mb` (default 20 MB, including concurrent trailing writes) into `<state-dir>/ollama-archives/` (keeping `--keep`, default 7 archives) and truncates the live log in place (`ftruncate(0)`).
3. **Atomic status report**:
   - Writes `var/janitor/status.json` (`last_run`, `ok`, per-step results, `warnings`, `errors`) atomically on completion and exits non-zero if any step failed.

Run manually against a standalone reference server when needed:

```sh
python3 services/code-index/app/janitor.py --url http://127.0.0.1:19631 --secrets-file services/code-index/private/secrets.json
```

For normal SantaWork operation on port `19898`, see [`../README.md`](../README.md) — no standalone server, `launchd` `.plist`, or janitor script is required.

# SantaWork Mission Control — Dashboard v3

> 🌐 **Language:** **English** | [ภาษาไทย](../../docs/th/dashboard-v2.md)

The directory remains `dashboard/v2/` and the JavaScript shell API remains `V2`, while the UI shell is **v3** (`V2.version === "3.0"`, 100% English UI). For installation, Boss harnesses, and CLI commands, see the [project README](../../README.md).

## Open Mission Control

From the repository root, start the SantaWork server (`SANTAWORK_PORT=19898`, runtime home `~/.santawork/` via `SANTAWORK_HOME`, config `config/santawork.json` seeded from `config/santawork-default.json`) and open `http://127.0.0.1:19898`:

```sh
python3 dashboard/server.py
```

`dashboard/server.py` serves the static SPA at `/`, the REST/SSE backend at `/api/*`, and all built-in CPU Central Services (`~/.santawork/central/*.db`: Worker-Memory, Knowledge Gate, Memory Reorganizer, Skill-Resolver, and Code-Index + folder watcher). No frontend build step is required.

You can also open Mission Control inside the native macOS AppKit + `WKWebView` app (`./apps/macos/build-app.sh` → `apps/macos/dist/SantaWork.app`, with rounded-squircle gift-factory icon, menu-bar tray icon, hide-to-tray on close, `⌘C`/`⌘V` clipboard support, and toolbar **Copy Mod Connect URL** button), the cross-platform desktop shells (`apps/desktop/` and `apps/tauri/`), or any remote/mobile browser over built-in **Automatic Remote Tunnels** (**Tailscale Funnel** or **Cloudflare Tunnel** in **Settings `#/settings`**).

## Seven workspaces / 14 tabs

| Workspace | Hash routes | What to do here |
|---|---|---|
| **Now** | `#/now` → `#/overview` | Monitor active work, stalled tasks, and decisions awaiting attention. |
| **Chat** | `#/chat` | Start or resume WebChat conversations (`pi` or `maki`), attach files, and select model/effort. |
| **Runs** | `#/runs` → `#/swarm` (Live Ops), `#/pipelines` (Pipelines), `#/agents` (Agents & Mail) | **Live Ops** tracks active sessions/tool telemetry and stops stuck work. **Pipelines** shows daily history, DAG waves, attempts, relays, and logs. **Agents & Mail** manages cross-host letters, threads, and the **`Default Pinned`** selector (`POST /api/pools/default-pinned`). |
| **Models** | `#/models` → `#/pool` (Pools), `#/providers` (Custom Providers) | Configure **`fast`** and **`pinned`** pools, select the Backend Worker Harness (`pi` or `maki`), edit **`Pi` and `Maki` binary paths** (`engine_policy.cli_paths`), manage Custom Providers with proxy failover, **Refresh Model List**, and toggle per-model **Ignore / Include** (`ignored_models`). |
| **Network** | `#/network` (`#/mesh` alias) | Pair SantaWork hosts (`/api/network/*`, renamed from `Mesh`), generate Invite Tokens, and elect the **Master** node for shared Central CPU services. |
| **Settings** | `#/settings` (General & Services), `#/proxies` (**Proxy Pool**) | Copy Mod Connect URLs (`<mod>/config/mod-connection.json` / `~/.santawork/mod-connection.json` / `SANTAWORK_DASHBOARD_URL`), choose **Human Response Language** (`response_language`, default **`English`**), run **Automatic Remote Tunnels** (Tailscale Funnel / Cloudflare Tunnel), configure & test **Jev Auto-Picker** (`/api/jev`), manage Code Index watched roots & Memory Reorganizer schedule, and edit the centralized HTTP/HTTPS/SOCKS5 **Proxy Pool** (`/api/proxies*`). |
| **Brain** | `#/brain` → `#/knowledge` (Gate), `#/memory` (Memory), `#/skills` (Skills), `#/codeindex` (Index) | Approve/reject proposals in **Gate**, search & reorganize **Memory**, manage clean opt-in Central **Skills** (starts at `0` skills / `0` injected stats, with **Clear Inject Stats** & **Clear Central Skills**), and query or watch folders in **Index**. |

Workspaces with multiple tabs (**Runs**, **Models**, **Settings**, and **Brain**) render a secondary tab bar. The global header search (`?q=`) is hidden on tabs that manage their own view state (`Overview`, `Chat`, `Pipelines`, `Custom Providers`, `Network`, `Settings`, and `Proxy Pool`).

- **Desktop:** collapse the sidebar to an icon rail; the browser persists this state in `santa.v3.rail`.
- **Mobile:** below 900 px, a fixed bottom navigation bar exposes the seven workspaces (auto-hiding when the virtual keyboard opens, in compact/fullscreen chat, or on viewports ≤ 500 px tall).
- **Command palette:** press **Cmd+K** or **Ctrl+K** (or click the header button) to jump to any workspace or tab, open a new chat, cycle the theme, or toggle the rail.

## Key UI Surfaces

![Live Ops Swarm](../../docs/images/live-ops-swarm.png)

![Model Pools & Pi/Maki API Harness](../../docs/images/model-pools.png)

![Custom Providers & Proxy Mapping](../../docs/images/custom-providers.png)

![Network & Master Election](../../docs/images/network-master.png)

![Agents & Cross-Machine Mail](../../docs/images/agents-mail.png)

![Settings — Mod Connect URLs, Auto-Tunnel & Jev](../../docs/images/settings-jev-tunnel.png)

## Models, Pools, Proxy Pool, Color Strips & WebChat

SantaWork has **zero external router dependency** and operates with **only two pools** (`fast` and `pinned`; there is no `normal` / `shared_pool` mode):

- **Backend Worker Harness & CLI Paths (`#/pool`):** `engine_policy.default_cli` in `config/santawork.json` supports **`pi`** and **`maki`** only (default `maki`; `claude` is a native subscription model provider, not a backend worker harness). Editable **`Pi` and `Maki` binary paths** (`engine_policy.cli_paths`) live directly on **Models → Pools (`#/pool`)**. If the selected `pi` or `maki` binary is missing, new chats and Custom Provider workers automatically fall back to the other installed harness (`pi` ↔ `maki`). Resumed chats keep their recorded CLI.
- **WebChat (`#/chat`):** `dashboard/svc_chat.py` runs interactive sessions on `pi` or `maki` (`_VALID_CLIS = ("pi", "maki")`) with Code Index context, just-in-time skill resolution, Memory recall, and dynamic `response_language` policy (default **`English`**). Changing a chat's active model never mutates worker pools.
- **Provider & CLI Color Strips (`--prov-color`):** color-coded strips across `#/pool` and `#/providers` visually distinguish native subscription providers — `agy`, `muse`, and `claude` (Claude subscription model list) — from each Custom Provider.
- **Proxy Pool (`#/proxies`) & Custom Providers (`#/providers`):** manage HTTP/HTTPS/SOCKS5 proxies centrally via `/api/proxies*`. Each Custom Provider maps an ordered list of `proxy_ids` with automatic failover (routed via `/api/provider-gateway/<id>`), supports **Refresh Model List** (`/api/providers/<id>/refresh-models`), and lets you toggle **Ignore / Include** per model (`ignored_models`) so hidden models stay out of `#/pool`.

| Pool | Dispatch |
|---|---|
| `fast` | Round-robin across `mode_routes.fast.rotation` (default clean list: `agy`, `claude`, `muse` subscription models) using `mode_routes.fast.effort` (`low` \| `medium` \| `high`, seeded at `medium`). |
| `pinned` | Job card routing (`mode_routes.pinned.cards`, seeded with clean `general` card only). Draws uniformly at random within the matched card while avoiding models with recent failures. Relays stay inside the card. **`Default Pinned`** (`mode_routes.pinned.default_boss`) is selected on **Runs → Agents & Mail (`#/agents`)** via `POST /api/pools/default-pinned`. |

**Jev Auto-Picker (`#/settings`, `/api/jev`):** when `mode_routes.pinned.jev` is enabled, Jev picks the pinned job category automatically. It defaults to **`OpenCode Free — jev-1.13-free`** (`https://opencode.ai/zen/v1/systemone`, `Authorization: Bearer public` or custom key, model `jev-1.13-free`), with presets for **TypeSafe Cloud**, **Vercel AI Gateway**, and **Custom URL**, plus **Test Jev** in `#/settings`.

**Save versus reset:** concurrent edits return **409 Conflict** — copy your changes, reload, and reapply. Reset restores defaults from `config/santawork-default.json`.

**Catalog visibility:** WebChat and the pool picker respect `config/chat_hidden_models.json` as well as each Custom Provider's `ignored_models` list. Hiding a model from the picker does not delete entries already saved in a pool. `python3 scripts/check-chat-models.py` probes model availability (pass `--apply` to update `config/chat_hidden_models.json`).

## Optional standalone preview

Keep the main server running on `127.0.0.1:19898`. In a second terminal, launch the standard-library preview server on `127.0.0.1:19890` (or override the port and upstream):

```sh
python3 dashboard/v2/serve_v2.py
```

```sh
SANTA_V2_PORT=19900 SANTA_V2_UPSTREAM=http://127.0.0.1:19898 python3 dashboard/v2/serve_v2.py
```

**The preview server is not a sandbox.** It binds loopback and proxies `/api/*` writes to the live SantaWork upstream — saving pools, clearing skills, or cancelling tasks mutates the real server state.

- Static assets are served from `dashboard/v2/static/` with `Cache-Control: no-cache`; path traversal outside that directory returns **403**. Both servers serve `/v2api/agent_log` locally for transcript inspection.
- The proxy forwards method, query string, and body (including binary uploads), validates write `Origin` headers before rewriting `Origin` for the upstream, passes upstream 4xx/5xx responses through, and returns **502** if the upstream is unreachable (120-second timeout).

## Extend the shell

Follow the [v3 shell contract](DESIGN.md). Paths below are relative to `dashboard/v2/`.

1. Add `static/tabs/<id>.js` and scoped styles in `static/tabs/<id>.css`. Include both in `static/index.html` (script loaded after `static/app.js`) using light/dark design tokens from `static/base.css`.
2. Call `V2.register` with `id`, `title`, `group`, `purpose`, and `mount(el, ctx)` (plus optional `keys`, `navMeta`, `unmount`). Update `WORKSPACES` and `SUB_LABELS` in `static/app.js` to attach the tab to one of the seven workspaces.
3. Persist shareable filter and selection state in the URL hash via `ctx.params` and `ctx.setParams`. Call `V2.api.get`, `post`, or `send`; wrap periodic refreshes in `ctx.poll` and report timestamps via `ctx.setFreshness`.
4. Render loading, empty, and error states with `V2.ui`, format values with `V2.fmt`, escape HTML strings with `V2.esc`, gate destructive actions behind `ctx.confirm`, and surface feedback with `ctx.announce` or `ctx.toast`.

## Preview server tests

From the repository root, verify static asset serving, traversal rejection, request forwarding, binary responses, origin checks, and upstream error handling:

```sh
.venv/bin/python -m pytest tests/test_dashboard_v2_serve.py -q
```

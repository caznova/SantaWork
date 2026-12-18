# SantaWork Desktop Shells (macOS, Windows, Linux)

Native and cross-platform desktop wrappers for **SantaWork Mission Control** (`http://127.0.0.1:19898`, `SANTAWORK_PORT=19898`, 100% English UI with 7 workspaces / 14 tabs).

SantaWork provides three desktop shells sharing the same background server (`dashboard/server.py`, live config `config/santawork.json` seeded from `config/santawork-default.json`, runtime home `~/.santawork/` via `SANTAWORK_HOME`):

1. **Native macOS app (`apps/macos/`)** — Swift AppKit + `WKWebView` bundle (`./apps/macos/build-app.sh` → `apps/macos/dist/SantaWork.app`) featuring the macOS rounded-squircle gift-factory icon, menu-bar tray icon, hide-to-tray on close, full `⌘C`/`⌘V` clipboard integration, and a native toolbar **Copy Mod Connect URL** button (copying the local or active tunnel URL for `<mod>/config/mod-connection.json` / `~/.santawork/mod-connection.json` / `SANTAWORK_DASHBOARD_URL`).
2. **Python desktop shell (`apps/desktop/santawork_desktop.py`)** — lightweight `pywebview` + `pystray` wrapper for Windows, Linux, and macOS.
3. **Tauri v2 desktop bundle (`apps/tauri/`)** — compiled native installers (`.app`/`.dmg` on macOS, `.msi`/`.exe` on Windows, `.AppImage`/`.deb` on Linux), automated in CI via `apps/ci/build-desktop.yml`.

## Shared runtime contract

- **Close-to-tray**: closing the window hides it without stopping active swarms or built-in CPU Central Services (`~/.santawork/central/*.db`). Reopen from the menu-bar/system-tray icon (*Open Mission Control*); only *Quit SantaWork* terminates the supervised server.
- **Desktop config**: `~/.santawork/desktop.json` (`port`: `19898`, `host`: `127.0.0.1`, `remote_url`, `auto_start_server`, `repo_root`, `page_zoom`: `1.0`, `text_scale`: `1.0`), overridable via `SANTAWORK_HOME`, `SANTAWORK_PORT`, `SANTAWORK_HOST`, and `SANTAWORK_ROOT`.
- **Server log**: `~/.santawork/logs/desktop-server.log` (rotated at 1 MB).
- **Tray menu** (all shells): status / viewed machine / network role, **Machines in Network** (mesh nodes from `/api/mesh/nodes`, falling back to `/api/mesh/status`, tagged `[MASTER]`/`[PEER]`/`[LOCAL]` with latency or offline; switching loads `/mesh-node/<node_id>/` keeping the `#/...` tab, plus *Return to This Machine*), **Jump to Section** (`#/overview` … `#/settings`), **View & Text Size** (Zoom In/Out/Actual Size, Text Larger/Smaller/Actual Text Size).
- **Zoom shortcuts**: `Ctrl/Cmd +`, `Ctrl/Cmd -`, `Ctrl/Cmd 0` (page zoom, stops 50%–200%) and `Ctrl/Cmd+Alt +/-/0` (text scale, 75%–200%). Tray changes persist to `desktop.json` (`page_zoom`, `text_scale`); in the Python shell shortcuts persist too, in Tauri they apply to the current page only.
- **Remote & mobile browser access**: no separate mobile client app or client certificates are required. Enable built-in **Automatic Remote Tunnels** in **Settings (`#/settings`)** — **Tailscale Funnel** (with automatic account login URL binding) or **Cloudflare Tunnel** (`cloudflared` Quick Tunnel `*.trycloudflare.com`, account login, or Zero-Trust token) — and open the HTTPS URL from any mobile or remote browser (authenticated with `access_token` from `~/.santawork/server-auth.json`). When a tunnel starts, `remote_url` in `~/.santawork/desktop.json` updates automatically so **Copy Mod Connect URL** copies the live remote endpoint.

## Native macOS app (`apps/macos/`)

```sh
./apps/macos/build-app.sh
open apps/macos/dist/SantaWork.app
```

Builds a self-contained AppKit + `WKWebView` `.app` bundle with the rounded-squircle gift-factory icon, menu-bar status item, hide-to-tray lifecycle, native `⌘C`/`⌘V` pasteboard bridge, and one-click **Copy Mod Connect URL** in the window toolbar.

## Python shell (`apps/desktop/santawork_desktop.py`)

```sh
pip install -r apps/desktop/requirements-desktop.txt        # pywebview, pystray, pillow (optional)
python apps/desktop/santawork_desktop.py                    # window + tray
python apps/desktop/santawork_desktop.py --headless-tray    # tray + default browser, no webview
python apps/desktop/santawork_desktop.py --self-test        # headless verification (CI)
```

Without `pywebview`, it opens Mission Control in the default browser; without a tray backend, it supervises `dashboard/server.py` until `Ctrl+C`. It attaches to an existing server answering `/api/status` on `127.0.0.1:19898`, or spawns one (`.venv\Scripts\python.exe` / `.venv/bin/python`, hidden console on Windows) and restarts crashed processes with `1s..30s` exponential backoff.

| OS | Launcher |
| --- | --- |
| Windows | Double-click `santawork-windows.vbs` (no console) or `santawork-windows.bat`; place a shortcut to the `.vbs` in `shell:startup` to launch at login. |
| Linux | `apps/desktop/install-linux-desktop.sh [--autostart]` installs *SantaWork* into the desktop application menu; or run `santawork-linux.sh`. |

Linux requires distro WebKitGTK and AppIndicator bindings for the native window and tray (e.g. `gir1.2-webkit2-4.1` and `gir1.2-ayatanaappindicator3-0.1`).

## Tauri v2 app (`apps/tauri/`)

Compiled native bundles for macOS, Windows (`.msi`/`.exe`), and Linux (`.AppImage`/`.deb`), built in CI by `apps/ci/build-desktop.yml` (copy into `.github/workflows/build-desktop.yml` when GitHub Actions `workflow` token scope is enabled). Build locally:

```sh
pip install pillow && python apps/tauri/make-icons.py
cd apps/tauri && npx @tauri-apps/cli@^2 build
```

The Tauri app reads the same `desktop.json` and supervises `dashboard/server.py` from a SantaWork checkout (`SANTAWORK_ROOT`, `repo_root`, or `~/projects/SantaWork`) on `port` / `SANTAWORK_PORT` (default `19898`) and `host` / `SANTAWORK_HOST`. Unit tests: `cargo test --manifest-path apps/tauri/Cargo.toml`.

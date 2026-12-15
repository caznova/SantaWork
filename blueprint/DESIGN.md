# SantaWork Architecture Blueprint

> 🌐 **Language:** **English** | [ภาษาไทย](../docs/th/blueprint.md)

## Purpose and layout

Give technical peers a passcode-gated reference for the complete **SantaWork v2** architecture:

- **Five Boss Harnesses & Mod Connections:** Claude Code, Antigravity, Codex, Pi, and ZCode sharing one SSOT policy (`templates/boss-policy.json`, dynamic `response_language` defaulting to `English`) and connecting to `http://127.0.0.1:19898` (`SANTAWORK_PORT=19898`) or active remote URLs via `<mod>/config/mod-connection.json`, `~/.santawork/mod-connection.json`, and `SANTAWORK_DASHBOARD_URL`.
- **DAG Swarm, Two-Pool Routing & Jev Auto-Picker:** `fast` (round-robin) and `pinned` (job-card uniform random avoiding recent failures, plus **`Default Pinned`** on `#/agents`) configured in `config/santawork.json` (seeded from `config/santawork-default.json`), with **Jev Auto-Picker** (`/api/jev`, defaulting to OpenCode Free `jev-1.13-free` with TypeSafe Cloud, Vercel AI Gateway, and Custom URL presets), native subscription CLIs (`agy`, `muse`, `claude`), Custom Providers (`#/providers`) with per-model Ignore/Include toggles and model refresh, centralized HTTP/HTTPS/SOCKS5 **Proxy Pool (`#/proxies`)** failover, and `pi` / `maki` worker harnesses (with editable binary paths on `#/pool`).
- **Built-in CPU Central Services (`~/.santawork/central/*.db`):** in-process ONNX CPU Worker-Memory + Knowledge Gate + Memory Reorganizer, clean opt-in Central Skill-Resolver (starting at `0` skills / `0` injected stats, with Clear Inject Stats & Clear Central Skills), and Code-Index + folder watcher — running inside SantaWork with zero external service daemons and zero Telegram notifications.
- **SantaWork Network & Agent Mail:** multi-host pairing and dynamic Master election (`#/network`, `/api/network/*`) for shared Central CPU services, paired with cross-host/cross-session Agent Mail (`#/agents`).
- **Mission Control, Native Desktop Apps & Automatic Remote Tunnels:** 100% English web UI across 7 workspaces / 14 tabs (`Now`, `Chat`, `Runs`, `Models`, `Network`, `Settings`, `Brain`), native macOS AppKit + `WKWebView` app (`apps/macos/dist/SantaWork.app` with rounded-squircle gift-factory icon, tray lifecycle, `⌘C`/`⌘V`, and toolbar **Copy Mod Connect URL**), cross-platform desktop shells (`apps/desktop/`, `apps/tauri/`), and built-in **Tailscale Funnel** & **Cloudflare Tunnel** (`cloudflared`) remote browser/mobile access.

Start with one system map, then explain each boundary, normal flow, and failover in reading order. Use labeled diagrams and captions, not a grid of interchangeable feature cards. Keep real hostnames, private paths, identifiers, and credentials out of the publication.

Treat each page as a drafting sheet: warm paper, left-aligned type, generous margins, and hairlines only where they clarify structure. Use a 4/8/16/24/32/48 px spacing scale, 4 px control corners, and no shadows. The gate is one narrow column, with a labeled password field and one action. Incorrect passcodes invite a retry; rate limits tell readers to wait. Errors appear inline, never as color alone.

## Visual tokens

| Role | Color |
| --- | --- |
| Canvas | `#F7F7F5` |
| Surface | `#FFFFFF` |
| Sunken | `#EFEFEC` |
| Hairline | `#E2E2DE` |
| Ink | `#1A1A18` |
| Secondary text | `#5C5C57` |
| Muted (non-text only) | `#7A7A74` |
| Ink Blue, the only primary accent | `#2457C5`; `--accent-weak: #E8EEFB` |
| Terracotta, errors and labeled dashed failover lines | `#C2410C`; `--warn-weak: #FFF3ED` |
| Healthy green, labeled healthy states | `#1E7A3E`; `--ok-weak: #EAF6EE` |

Use `-apple-system, BlinkMacSystemFont, "Sarabun", "Noto Sans Thai", "Segoe UI", system-ui, sans-serif` for prose and `ui-monospace, "SF Mono", Menlo, Consolas, monospace` for technical labels and code. Use tabular figures for numbers. No web font downloads, purple gradients, glows, or emoji decorations.

## Accessibility and output

Maintain at least 4.5:1 text contrast and a visible 2 px `:focus-visible` outline. Give controls at least 44 px of height. Use static layouts by default and honor `prefers-reduced-motion`. From 375 px to 1440 px, reflow prose and controls without page-level horizontal scrolling; provide equivalent text for diagrams. For print, use ink on white, hide controls, and keep diagram labels, line patterns, and captions legible without color.

## Publishing boundary

Keep the blueprint origin on loopback behind an HTTPS reverse proxy (or SantaWork's built-in Tailscale Funnel / Cloudflare Tunnel). The proxy must overwrite or remove client-supplied `CF-Connecting-IP`, `X-Forwarded-For`, `X-Forwarded-Proto`, and `CF-Visitor` before setting trusted values. Do not cache responses at the proxy or CDN. The gate discloses no architectural content or assets before authentication.

# SantaWork Dashboard v2 — DESIGN.md

Applies the `ux-ui-craft` skill (~/.claude/skills/ux-ui-craft). Every tab module MUST follow this file.
v2 lives in `dashboard/v2` and talks to the `/api/*` backend.

## v3 shell contract (supersedes §2 nav and §3 colour values; `V2.version === "3.0"`, API unchanged)

- **Workspaces** (`WORKSPACES` in app.js): Now `overview` · Chat `chat` · Runs `swarm|pipelines|agents`
  (Live Ops · Pipelines · Agents & Mail) · Models `pool` · Brain `knowledge|memory|skills|codeindex`
  (Gate · Memory · Skills · Index). Hash aliases `#/now|runs|models|brain` resolve to the default tab.
  Tabs registered outside these render in an extra sidebar group under their `group`.
- **Chrome**: desktop sidebar is a 204px ↔ 56px icon rail (`#rail-toggle-btn`, `:root.rail-collapsed`,
  `localStorage santa.v3.rail`). `#subnav-bar` shows only for multi-tab workspaces and mirrors nav badges.
  `#bottom-nav` (5 columns) is fixed under 900px; `--bottom-nav-h` is 56px there, 0 on desktop and when
  `:root.is-kb-open|chat-compact|chat-fullscreen` or height ≤ 500px. Every `[data-nav-meta=<id>]` stays in `#nav`.
- **Header**: 44px topbar; `#cmd-btn` / ⌘K / Ctrl+K opens the command palette (pages, workspaces, New chat,
  Switch theme, Toggle sidebar rail). The filter box hides on tabs that ignore `?q=` (overview, chat, pipelines).
  Page purpose is sr-only under 900px. `SantaWork-Mobile` user agents get `:root.is-ios-app` (8px page gutters).
- **Tokens**: OLED-harmonised dark (`#0E0E0D` canvas, `#161615` surface, `#1F1F1D` elevated, `#7BA4FF` accent)
  and warm paper light (`#F6F6F3` / `#FFFFFF`); radii `--r-ctl 6px · --r-panel 10px · --r-sheet 14px`.
  No gradients, glows or emoji in chrome; icons are 17px monochrome 1.5px-stroke SVG.
- **Tables**: `V2.ui.table` stamps `td[data-label]`; under 720px rows become stacked cards with visible row actions.

## 1. The job

- Single operator or team running Claude swarms on a private network. Used in desktop browsers and inside the
  SantaWork responsive WebView (375px wide up to 1600px+).
- Primary question (operational): **"What is running, what is stuck, what needs my decision right now?"**
  Secondary (analytical, per tab): why a run was slow, what memory/skills exist.
- Every tab declares in a code comment at the top which it is: operational / analytical / admin-action / admin-info / workspace.

## 2. Information architecture

Left sidebar (216px; below 900px it becomes a top bar + drawer opened by a "Menu" button). Groups, sentence case, no emoji:

| Group | Item (route) | Nav meta on the right |
|---|---|---|
| Now | Overview `#/overview` (default route) | count of items needing action |
| Work | Chat `#/chat` · Agents `#/agents` · Swarm `#/swarm` · Pipelines `#/pipelines` | running agents · — · — · — |
| Config | Model pool `#/pool` | "unsaved" when dirty |
| Knowledge | Memory `#/memory` · Knowledge gate `#/knowledge` · Skills `#/skills` · Code index `#/codeindex` | service status shape · pending count · status · status |

Page header (every route): `<h1>` page title (tabindex -1), one-line purpose in muted text, page actions right-aligned,
data freshness ("updated 4 s ago" / "stale since 10:42 — retrying") in the header row.
Global header strip (top of main area): swarm state, loop alert banner (only when active), theme toggle.

## 3. Tokens (define in base.css as CSS custom properties; tabs use ONLY tokens)

Type
- `--font-ui: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;` (native, no web font download)
- `--font-mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;` for ids, paths, model names, code, diff.
- Scale (px / line-height): 12/16 caption · 13/18 table & secondary · 14/20 body · 16/24 section title · 20/28 page title · 28/32 KPI value.
- Weights: 400, 500, 600 only. Sentence case everywhere. NO all-caps labels, NO letter-spaced eyebrows, NO serif accents.
- `font-variant-numeric: tabular-nums` on every number, right-aligned in tables.

Space (4px base): `--s1 4px --s2 8px --s3 12px --s4 16px --s5 24px --s6 32px --s7 48px`. No other values.

Neutrals (warm slate, 10 steps) — light theme:
`--n0 #FFFFFF --n50 #F7F7F5 --n100 #EFEFEC --n200 #E2E2DE --n300 #CBCBC6 --n400 #A3A39D --n500 #7A7A74 --n600 #5C5C57 --n700 #43433F --n800 #2B2B28 --n900 #1A1A18`
Semantic: `--bg-canvas: n50; --bg-surface: n0; --bg-sunken: n100; --line: n200; --text: n900; --text-2: n600; --text-3: n500`.
Dark theme (system preference by default, toggle stored in localStorage `santa.v2.theme`): canvas #141413, surface #1C1C1A,
sunken #232321, line #33332F, text #ECECE8, text-2 #A8A8A1, text-3 #85857E. Body text contrast ≥ 7:1, secondary ≥ 4.5:1.

Accent (ONE hue): ink blue — light `--accent #2457C5`, `--accent-weak #E8EEFB`; dark `--accent #8AAEFF`, `--accent-weak #1E2A44`.
Reason: interaction colour must not collide with status colours (red/amber/green) and must not be the mascot red.
Accent is used ONLY for: primary button, links, focus ring, selected row/nav item, running state.

Status (always colour + shape + word, never colour alone):
| state | colour (light/dark) | glyph |
|---|---|---|
| ok | #1E7A3E / #5CC984 | ● filled circle |
| warn | #9A6200 / #E2A53A | ▲ triangle |
| error | #B42318 / #F0786C | ■ square |
| idle / unknown | text-3 | ○ hollow circle |
| running | accent | ◐ half circle (rotates only if motion allowed) |
Implemented once as `V2.ui.status(state, label)`.

Shape & depth
- Radius: 4px controls/chips, 6px panels and menus. No pills except filter chips and counts.
- Separation by background tone (canvas vs surface) and spacing first; 1px `--line` only for tables, inputs, panel outlines.
- Shadows only on floating layers: menu `0 4px 6px rgba(0,0,0,.12)`, drawer/modal `0 15px 35px rgba(0,0,0,.2)`. No coloured shadows, no glows.
- NO gradients, NO coloured top/left border stripes on cards, NO icon-in-circle decorations, NO emoji in nav/headers/buttons.

Motion: `--dur-fast 120ms` (hover/press), `--dur 200ms` (drawer/panel). `@media (prefers-reduced-motion: reduce)` → 0ms and no spinner rotation.

Density: tables default 40px rows, toggle Compact 32 / Regular 40 / Relaxed 48, stored per table in localStorage.
Hit targets ≥ 32px on desktop, ≥ 44px under 900px width.

## 4. Behaviour contracts

- **Routing:** hash routes `#/<tab>?k=v`. Tabs keep view state (filters, search, selected id, sub-view, time range) in the
  query so reload/back/share restores it. On route change: set `document.title = "<Page> · SantaWork"`, focus the `<h1>`,
  announce via the shared `aria-live="polite"` region.
- **Polling:** only the visible route polls; stop when `document.hidden`; exponential backoff on errors (max 60 s); keep last
  good data on screen and mark it stale rather than blanking. The shell shows freshness from `ctx.setFreshness(ts)`.
- **Loading:** nothing for < 300 ms; then a skeleton that mirrors the real layout (`V2.ui.skeleton`). Never a full-page spinner.
- **Empty:** first-use empty says what will appear and the one action to get it; no-results-after-filter names the filter and
  offers "Clear filters". Never a blank panel.
- **Errors:** what failed in plain words + why (server message) + Retry. One widget failing never blanks the page.
- **Safety:** routine actions act immediately + Undo toast where the API allows; destructive/irreversible actions confirm with
  outcome-labelled buttons ("Reject 3 proposals" / "Keep"). Never Yes/No. Never `window.confirm`.
- **Keyboard:** everything reachable by Tab; visible `:focus-visible` ring (2px accent, 2px offset); Esc closes drawers/menus and
  returns focus; `/` focuses the page search; `g` then `o/c/a/s/h/p/m/k/i/x` jumps to a route (h = Pipelines, x = code index).
- **Numbers & time:** relative time ("3 min ago") with absolute timestamp in `title`; durations "1.2 s", "4 min 10 s";
  big counts "12,431"; precision matched to the decision.
- **Copy:** concrete product nouns (worker, pool, proposal, memory, skill, index). Existing Thai explanatory strings may stay.

## Pipelines — daily history & DAG

Operators use Pipelines to review what ran on a given day and trace task dependencies; live worker monitoring stays in Swarm. The calendar enables only dates with matching runs. Previous/next day skips empty dates; a separate pager moves through runs within the selected day without changing dates. Keep the selected day, status filter and within-day page in the hash query so Back, reload and shared links restore the view. On mobile, a labelled disclosure toggles the calendar without hiding the run list. Reuse §3 typography, spacing, focus and status tokens.

## Chat composer effort

The chat workspace exposes a labelled Effort select above the message row, including new/no-project and resumed chats. Reuse the existing type, neutral/blue tokens, 4px spacing scale and control radius; no new shadows or motion. Targets are at least 44px. Save through the existing per-chat settings endpoint, disable while busy/saving, and restore the stored value with an error toast on failure. Settings and composer show the same value. The workspace fills the remaining viewport rather than imposing a minimum height that pushes the composer below landscape screens; messages scroll independently. Keep safe-area padding and the existing long-text truncation. At heights up to 500px, omit the redundant page heading and desktop typing hint so the conversation header, transcript and composer fit landscape/reduced-height viewports. The conversation column fills the thread width (no 760px reading column), and the pinned viewport custom properties stop following the visual viewport whenever it is scaled so the shell tracks the real window again. The chat shell divides its viewport custom properties by the root element's CSS zoom (the SantaWork app's page zoom) and recomputes on a root ResizeObserver, since a zoom change fires no window resize.

## Chat — mobile

- The job is to read a reply and continue a conversation, not monitor dashboard telemetry. Under 900px (and coarse-pointer phones up to 1100px in landscape), omit the redundant page heading; use one compact thread header. Connection details remain in More. Short viewports also omit the global telemetry strip, with an Overview link in the thread header to keep navigation reachable. Desktop keeps its navigation and session columns.
- Model and labelled Effort share one composer row; truncate the model, never the effort control. Model opens the existing settings drawer at its model section. Use 16/24 system text for touch input (avoids iOS focus zoom) and mobile messages; 44px actions, including landscape. Drafts grow to 140px, but stay one line in viewports up to 500px high so the transcript still fits above a keyboard.
- Follow `visualViewport` height/offset on resize and scroll, not keyboard guesses or device names; leave pinch zoom browser-owned. Keep CSS `100dvh` fallback, clean listeners on route exit, and retain safe-area gutters without adding a second native inset.
- Session navigation is a full-height sheet on phones; hidden controls cannot take focus, Escape/Close return to Chats, and the conversation is inert while the sheet is open. Focus New chat rather than Search on opening to avoid summoning the keyboard unnecessarily.
- Neutral user surfaces and 24px turn spacing distinguish speakers. Assistant text uses the primary text token, including streaming. Code and tables own horizontal scrolling; HTTP(S) links remain selectable/openable without interpreting HTML. Tool/thinking details stay collapsed unless the user explicitly expands thinking.
- Jump to latest floats inside the transcript viewport, outside its scrolling content; reading earlier replies must not move the reader. Existing focus rings, neutral surfaces, radius 4/6, reduced-motion and one ink-blue accent apply unchanged. No new palette or decoration tokens.

## Agents — operational mail directory

- Job: on a 390px phone, identify which host/session is working or needs a decision, then inspect delivery and the latest peer recap. No analytics or decorative totals.
- Reuse §3 unchanged: native UI/mono type, 4px spacing, warm-slate ramp, ink-blue interaction accent, radius 4/6, neutral floating shadows, 120/200ms motion. Status always has a glyph and text; secondary operational text uses `--text-2` for contrast.
- Directory and Threads are list modes. Group directory rows by host; expose host/role/state/project and ended filters in a disclosure to preserve phone space. Detail replaces the list below 720px with a Back link; desktop keeps two panes. Every action/summary is at least 44px. Paths and IDs wrap, not the viewport.
- Letters are oldest-first, receipts stay attached to their letter; peer events are quiet inline rows and system decisions quieter still. Revisions show the latest body plus a collapsible changelog. Continue and Close are explicit, confirmed outcomes. Sending never claims delivery until receipts say so.
- Initial loading uses the shell skeleton; empty-first-use explains the directory/mail, filtered-empty offers Clear filters. Offline retains the last successful data with an explicit timestamp; configured=false is one line. Poll every five seconds only while visible. Preserve focus, drafts, expanded recaps and scroll across updates.
- Local chat remains the critical path: its original fetch/render completes without awaiting bus requests. Only then start an independent directory poll. Missing/unavailable bus returns the original local list and controls silently. Non-chat and remote rows use the shared read-only Agents session detail, never a local chat composer.

## 5. Shared API exposed by app.js (tabs must use these, not re-implement)

```js
V2.register({ id, title, group, purpose, keys, mount(el, ctx), unmount(), navMeta(): Promise<{text?, state?}> })
ctx = { params, setParams(obj, {replace}), setFreshness(ts|null, {stale}), poll(fn, ms), toast(msg, {undo?, kind?}),
        confirm({title, body, confirmLabel, cancelLabel, danger}) -> Promise<bool>, announce(text) }
V2.api.get(path, query) / V2.api.post(path, body)   // JSON, throws Error(message) with server message
V2.ui.status(state,label) skeleton(el, rows, kind) empty(el,{title, body, actionLabel, onAction}) error(el,{what, why, onRetry})
V2.ui.table(el, {columns:[{key,label,align,mono,width,render}], rows, rowKey, density, sort, onSort, selectable, onSelect,
            bulkActions, rowActions, emptyState})   // header aligned with content, sticky header, keyboard row nav (j/k)
V2.ui.chips(el, filters, onRemove, onClearAll)  V2.ui.drawer({title, content, onClose})  V2.ui.menu(anchor, items)
V2.fmt.rel(ts) abs(ts) dur(seconds) num(n) bytes(n)  V2.esc(text)
```
Tab files: `dashboard/v2/static/tabs/<id>.js` (+ optional `<id>.css`, scoped under `.t-<id>`). A tab never touches another tab's DOM.

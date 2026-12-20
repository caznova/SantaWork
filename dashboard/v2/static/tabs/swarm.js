/* Tab type: operational first, analytical second (DESIGN.md §1).
 *
 * Swarm tab — operational monitoring and control of Claude boss sessions, subagents,
 * and swarm workers across projects, plus analytical timeline and performance breakdown.
 *
 * URL state contract:
 *   #/swarm?range=1800&agent=<id>&q=<filter>&sort=<key>:<dir>&perf_win=<sec> (agent highlights, never filters)
 */
(function () {
"use strict";

const MIN_SPAN = 30;
const MAX_SPAN = 3600;
const DEFAULT_SPAN = 1800; // default 30m (10m=600, 30m=1800, 1h=3600)
const DEFAULT_PERF_WINDOW_S = 6 * 3600; // 6h default profiler window
const FULL_LOG_LIMIT = 2000; // /api/events has only a global newest-N limit, no agent filter or cursor
const LIVE_LOG_LIMIT = 100;
const THINKING_LOG_LIMIT = 200;
const THINKING_POLL_MS = 3000;

const COLLAPSED_PROJ_KEY = "santa.v2.swarm.collapsedProjects";
const COLLAPSED_BOSS_KEY = "santa.v2.swarm.collapsedBosses";
const THINKING_ON_KEY = "santa.v2.swarm.thinkingOn";
const DRAWER_THINKING_KEY = "santa.v2.swarm.drawerThinkingOn";
const ANALYTICS_OPEN_KEY = "santa.v3.swarm.analyticsOpen";

function loadSet(key) {
  try {
    const raw = localStorage.getItem(key);
    return new Set(raw ? JSON.parse(raw) : []);
  } catch {
    return new Set();
  }
}

function saveSet(key, set) {
  try {
    localStorage.setItem(key, JSON.stringify(Array.from(set)));
  } catch { /* ignore */ }
}

function loadBool(key, fallback) {
  try {
    const v = localStorage.getItem(key);
    if (v === "1" || v === "true") return true;
    if (v === "0" || v === "false") return false;
  } catch { /* ignore */ }
  return fallback;
}

function saveBool(key, val) {
  try {
    localStorage.setItem(key, val ? "1" : "0");
  } catch { /* ignore */ }
}

/** DOM builder helper matching app.js convention (safe text/node creation). */
function h(tag, attrs) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const k of Object.keys(attrs)) {
      const v = attrs[k];
      if (v == null || v === false) continue;
      if (v === true) node.setAttribute(k, "");
      else if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "html") node.innerHTML = v;
      else if (k.slice(0, 2) === "on" && typeof v === "function") node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v);
    }
  }
  for (let i = 2; i < arguments.length; i++) {
    const c = arguments[i];
    if (c == null || c === false) continue;
    node.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
  return node;
}

const harnessNames = { claude: "Claude", agy: "Antigravity", antigravity: "Antigravity", codex: "Codex", pi: "Pi", zcode: "ZCode", maki: "Maki" };
function harnessBadge(hId, prefix = "") {
  if (!hId) return null;
  return h("span", { class: "sw-harness-badge", "data-harness": hId,
    title: "Origin harness: " + ({ claude: "Claude Code", pi: "Pi" }[hId] || harnessNames[hId] || hId),
    text: prefix + (harnessNames[hId] || hId) });
}

function cliBadge(cli, kind) {
  if (kind === "script") cli = "script";
  else if (!["pi", "claude", "codex", "maki", "agy", "muse"].includes(cli)) return null;
  return h("span", { class: "sw-cli-badge mono", "data-cli": cli, title: "Worker execution CLI: " + cli,
    text: cli === "script" ? "sh" : "CLI: " + cli });
}

function chip(text, title) {
  return text ? h("span", { class: "sw-meta-chip mono", text, title }) : null;
}

function workerMeta(c) {
  const j = c.jev_meta || {};
  const pool = [c.task_mode || (c.pinned_job || c.pinned_card ? "pinned" : ""), c.pinned_card, c.pinned_job];
  const jev = [j.jev_card || j.jev_name || j.jev_fallback, j.jev_p != null ? Math.round(100 * j.jev_p) + "%" : ""].filter(Boolean).join(" · ") || c.jev_line;
  const attempts = Array.isArray(c.attempts) && c.attempts;
  const chips = [chip(c.depends_on?.length && "deps: " + c.depends_on.join(", ")), chip([...new Set(pool.filter(Boolean))].join(" · "), "Worker pool and card"), chip(c.pool_remap),
    chip(jev && "Jev: " + jev, c.jev_line), attempts?.length ? chip("attempt #" + attempts.length,
      attempts.slice().reverse().find((a) => a.reason)?.reason || "Worker attempts") : null,
    chip(c.headSha?.slice(0, 8), c.headSha), chip(c.hasUncommittedChanges == null ? "" : c.hasUncommittedChanges ? "Uncommitted changes" : "Clean worktree")].filter(Boolean);
  return chips.length ? h("div", { class: "sw-worker-meta" }, ...chips) : null;
}

function isLiveStatus(st) {
  const s = String(st || "").toLowerCase();
  return s === "active" || s === "running";
}

function mapV2State(st, running) {
  if (running) return "running";
  const s = String(st || "").toLowerCase();
  if (s === "running" || s === "active") return "running";
  if (s === "completed" || s === "ok") return "ok";
  if (s === "failed" || s === "error") return "error";
  if (s === "warn" || s === "stale") return "warn";
  return "idle";
}

function niceStep(span) {
  const steps = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400];
  return steps.find((s) => span / s <= 8) || 86400;
}

/** Lane-label column width for a given wrap width; the pointerdown drag guard uses it too. */
function timelineLabelWidth(w) {
  if (w < 520) return 124; // narrow: compact labels
  if (w >= 700) return 300; // wide (1024px viewport ≈ 726px wrap): full agent names fit
  return 210;
}

function fmtClock(ts, withSec) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return pad(d.getHours()) + ":" + pad(d.getMinutes()) + (withSec ? ":" + pad(d.getSeconds()) : "");
}

function fmtMsShort(ms) {
  if (ms == null || isNaN(ms) || ms <= 0) return "—";
  const n = Number(ms);
  if (n < 1000) return Math.round(n) + " ms";
  return V2.fmt.dur(n / 1000);
}

const SPAN_META = {
  think:    { label: "Think",       short: "THK", fill: "var(--text-3)", pat: "url(#pat-think)",    stroke: "var(--text-2)" },
  bash:     { label: "Bash",        short: "BSH", fill: "var(--ok)",     pat: "url(#pat-bash)",     stroke: "var(--ok)" },
  tools:    { label: "Tools",       short: "TLS", fill: "var(--accent)", pat: "none",               stroke: "var(--accent)" },
  delegate: { label: "Delegated",   short: "DLG", fill: "var(--warn)",   pat: "url(#pat-delegate)", stroke: "var(--warn)" },
  running:  { label: "Running now", short: "RUN", fill: "var(--accent)", pat: "url(#pat-running)",  stroke: "var(--accent)" },
};

/* ── Main Tab Registration ─────────────────────────────────────────────────── */

let unmountCleanup = null;

V2.register({
  id: "swarm",
  title: "Swarm",
  group: "Work",
  keys: "s",
  purpose: "Active agents, live tool timelines, and worker execution — inspect or stop stuck runs.",

  async navMeta(shared) {
    try {
      const get = shared?.get || V2.api.get;
      const h = await get("/api/hierarchy");
      const projects = (h && h.projects) || [];
      let active = 0;
      for (const p of projects) {
        for (const b of p.bosses || []) {
          if (isLiveStatus(b.status) || b.running) active++;
          for (const c of b.children || []) {
            if (isLiveStatus(c.status) || c.running) active++;
          }
        }
        for (const o of p.orphans || []) {
          if (isLiveStatus(o.status) || o.running) active++;
        }
      }
      if (active > 0) return { text: String(active), state: "running" };
      return { text: "idle", state: "idle" };
    } catch {
      return {};
    }
  },

  mount(rootEl, ctx) {
    rootEl.classList.add("t-swarm");

    // State
    const collapsedProjects = loadSet(COLLAPSED_PROJ_KEY);
    const collapsedBosses = loadSet(COLLAPSED_BOSS_KEY);
    const streamPositions = new Map();
    const thinkingLogs = new Map();
    const expandedThinking = new Set();
    const thinkingOnByCard = new Map();
    const keyAliases = new Map(); // worker:<pipeline>:<id> → node_id key, once merged server-side
    let fullLog = null;
    let mounted = true;
    let showAllIdle = ctx.params.all === "1";

    // Range state: span in URL (?range=1800), end=null means live follow
    let spanSec = Math.min(MAX_SPAN, Math.max(MIN_SPAN, Number(ctx.params.range) || DEFAULT_SPAN));
    let rangeEnd = null; // null = live follow; number = paused epoch seconds
    let perfWindowS = Number(ctx.params.perf_win) || DEFAULT_PERF_WINDOW_S;

    // Sort state for performance table: null keeps the server's order (projects
    // alphabetical, bosses by first_seen, children in spawn order). Only an explicit
    // header click or ?sort= reorders — a default elapsed-desc sort reshuffled rows
    // on every poll because elapsed grows for running agents.
    let sortSpec = null;
    if (ctx.params.sort) {
      const parts = String(ctx.params.sort).split(":");
      if (parts[0]) sortSpec = { key: parts[0], dir: parts[1] === "asc" ? "asc" : "desc" };
    }

    // Ensure default range is reflected in URL if missing
    if (!ctx.params.range) {
      ctx.setParams({ range: spanSec }, { replace: true });
    }

    // Cached server payloads
    let hierData = null;
    let highlightPending = Boolean(selectedKey());
    let tlData = null;
    let perfByKey = {};
    let perfFetchedAt = 0;
    let projStatusCache = {};
    let projStatusAt = {};
    let firstLoadDone = false;
    let tlSeq = 0;

    // UI references
    ctx.actions.textContent = "";
    const activeCountChip = h("span", { class: "sw-header-count" }, V2.ui.status("idle", "0 active"));
    const rangeGroup = h("div", { class: "sw-range-group", role: "group", "aria-label": "Timeline time range" });
    const rangeBtns = [
      { label: "10m", span: 600 },
      { label: "30m", span: 1800 },
      { label: "1h",  span: 3600 },
    ].map((item) => {
      const b = h("button", {
        type: "button",
        class: "btn sm" + (spanSec === item.span && rangeEnd === null ? " primary" : ""),
        "aria-pressed": String(spanSec === item.span && rangeEnd === null),
        text: item.label,
        onclick: () => setTimeRange(item.span, null),
      });
      b.dataset.span = String(item.span);
      rangeGroup.append(b);
      return b;
    });

    const liveBtn = h("button", {
      type: "button",
      class: "btn sm sw-live-toggle" + (rangeEnd === null ? " primary" : ""),
      "aria-pressed": String(rangeEnd === null),
      onclick: () => {
        if (rangeEnd === null) {
          rangeEnd = Date.now() / 1000;
        } else {
          rangeEnd = null;
        }
        syncRangeButtons();
        drawTimeline();
        if (rangeEnd === null) fetchTimelineData();
      },
    }, V2.ui.status(rangeEnd === null ? "running" : "idle", rangeEnd === null ? "Live" : "Paused"));

    ctx.actions.append(activeCountChip, rangeGroup, liveBtn,
      h("a", { class: "btn ghost sm", href: "#/pipelines", text: "Pipeline history" }));
    syncRangeButtons();

    function syncRangeButtons() {
      for (const b of rangeBtns) {
        const match = Number(b.dataset.span) === Math.round(spanSec) && rangeEnd === null;
        b.className = "btn sm" + (match ? " primary" : "");
        b.setAttribute("aria-pressed", String(match));
      }
      liveBtn.className = "btn sm sw-live-toggle" + (rangeEnd === null ? " primary" : "");
      liveBtn.setAttribute("aria-pressed", String(rangeEnd === null));
      liveBtn.title = rangeEnd === null
        ? "Live follow: the timeline right edge tracks now. Click to pause."
        : "Paused at " + fmtClock(rangeEnd, true) + ". Click to resume live follow.";
      liveBtn.textContent = "";
      liveBtn.append(V2.ui.status(rangeEnd === null ? "running" : "idle", rangeEnd === null ? "Live" : "Paused"));
    }

    function viewRange() {
      const now = Date.now() / 1000;
      const until = rangeEnd === null ? now : Math.min(rangeEnd, now);
      return { since: until - spanSec, until };
    }

    function setTimeRange(newSpan, newEnd) {
      spanSec = Math.min(MAX_SPAN, Math.max(MIN_SPAN, newSpan));
      rangeEnd = newEnd;
      ctx.setParams({ range: spanSec }, { replace: false });
      syncRangeButtons();
      drawTimeline();
      fetchTimelineData();
    }

    // Search and idle visibility remain filters; ?agent= is a non-filtering highlight.
    const chipsSlot = h("div", { class: "v2-chips", hidden: "" });

    // 1. Timeline panel
    const tlRangeMeta = h("span", { class: "caption num sw-tl-meta", text: "" });
    const tlSpanBadge = h("span", { class: "caption num sw-tl-badge", text: "0 spans" });
    const tlWrap = h("div", { class: "sw-tl-wrap" });
    const tlSvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    tlSvg.setAttribute("class", "sw-timeline-svg");
    tlSvg.setAttribute("role", "img");
    tlSvg.setAttribute("aria-label", "Agent activity timeline");
    tlWrap.append(tlSvg);

    const tlTooltip = h("div", { class: "sw-tooltip", hidden: "", role: "tooltip" });
    tlWrap.append(tlTooltip);

    const tlLegend = h("div", { class: "sw-tl-legend", "aria-label": "Activity type legend" },
      legendItem("think", "Think (THK · diagonal hatch)"),
      legendItem("bash", "Bash (BSH · vertical stripe)"),
      legendItem("tools", "Tools (TLS · solid)"),
      legendItem("delegate", "Delegated (DLG · crosshatch)"),
      legendItem("running", "Running now (RUN · dotted)")
    );

    const tlPanel = h("section", { class: "panel sw-panel-tl sw-analytics-section", id: "sw-panel-tl", "aria-labelledby": "sw-tl-title" },
      h("div", { class: "sw-panel-head" },
        h("div", { class: "sw-panel-title-group" },
          h("h2", { class: "panel-title", id: "sw-tl-title", text: "Timeline" }),
          tlRangeMeta
        ),
        h("div", { class: "sw-panel-controls" },
          tlSpanBadge,
          h("button", {
            type: "button",
            class: "btn ghost sm",
            title: "Zoom in time window",
            onclick: () => setTimeRange(Math.max(MIN_SPAN, Math.round(spanSec / 1.5)), rangeEnd),
            text: "Zoom in",
          }),
          h("button", {
            type: "button",
            class: "btn ghost sm",
            title: "Zoom out time window",
            onclick: () => setTimeRange(Math.min(MAX_SPAN, Math.round(spanSec * 1.5)), rangeEnd),
            text: "Zoom out",
          })
        )
      ),
      tlWrap,
      tlLegend
    );

    // Pan / wheel zoom on timeline
    let dragState = null;
    tlWrap.addEventListener("pointerdown", (ev) => {
      if (ev.target.closest("[data-span-idx]") || ev.target.closest("[data-boss-toggle]") || ev.target.closest("[data-agent-focus]")) return;
      const rect = tlWrap.getBoundingClientRect();
      const labelW = timelineLabelWidth(rect.width);
      if (ev.clientX - rect.left < labelW) return; // inside label column
      dragState = { startX: ev.clientX, origEnd: rangeEnd === null ? Date.now() / 1000 : rangeEnd, plotW: Math.max(100, rect.width - labelW - 8) };
      tlWrap.classList.add("is-dragging");
      tlWrap.setPointerCapture(ev.pointerId);
    });
    tlWrap.addEventListener("pointermove", (ev) => {
      if (!dragState) return;
      const dx = ev.clientX - dragState.startX;
      if (Math.abs(dx) < 3) return;
      const dt = (dx / dragState.plotW) * spanSec;
      const now = Date.now() / 1000;
      const nextEnd = Math.min(now, dragState.origEnd - dt);
      rangeEnd = now - nextEnd < 2 ? null : nextEnd;
      syncRangeButtons();
      drawTimeline();
    });
    const endDrag = () => {
      if (!dragState) return;
      dragState = null;
      tlWrap.classList.remove("is-dragging");
      const { since, until } = viewRange();
      fetchTimelineData(since, until);
    };
    tlWrap.addEventListener("pointerup", endDrag);
    tlWrap.addEventListener("pointercancel", endDrag);

    // 2. Performance Hierarchy Table + Agent Stream Cards Panel
    const perfCountLabel = h("span", { class: "caption num", text: "0 agents" });
    const perfWinSelect = h("select", {
      class: "sw-perf-win-select",
      "aria-label": "Profiler aggregation window",
      onchange: (ev) => {
        perfWindowS = Number(ev.target.value) || DEFAULT_PERF_WINDOW_S;
        ctx.setParams({ perf_win: perfWindowS === DEFAULT_PERF_WINDOW_S ? null : perfWindowS }, { replace: true });
        perfFetchedAt = 0;
        refreshAll(true);
      },
    },
      h("option", { value: "900", text: "Perf window: 15m" }),
      h("option", { value: "3600", text: "Perf window: 1h" }),
      h("option", { value: "21600", text: "Perf window: 6h" }),
      h("option", { value: "86400", text: "Perf window: 24h" })
    );
    perfWinSelect.value = String(perfWindowS);

    const showIdleBtn = h("button", {
      type: "button",
      class: "btn ghost sm",
      "aria-pressed": String(showAllIdle),
      text: showAllIdle ? "Active only" : "Show idle",
      onclick: () => {
        showAllIdle = !showAllIdle;
        showIdleBtn.textContent = showAllIdle ? "Active only" : "Show idle";
        showIdleBtn.setAttribute("aria-pressed", String(showAllIdle));
        ctx.setParams({ all: showAllIdle ? "1" : null }, { replace: true });
        renderPerformanceAndCards();
      },
    });

    const collapseAllBtn = h("button", {
      type: "button",
      class: "btn ghost sm",
      text: "Collapse all",
      onclick: () => setAllCollapsed(true),
    });
    const expandAllBtn = h("button", {
      type: "button",
      class: "btn ghost sm",
      text: "Expand all",
      onclick: () => setAllCollapsed(false),
    });

    const perfTableMount = h("div", { class: "sw-perf-table-mount", id: "sw-perf-table" });
    const streamDetailsMount = h("div", { class: "sw-stream-mount" });

    const perfPanel = h("section", { class: "panel sw-panel-perf sw-analytics-section", id: "sw-panel-perf", "aria-labelledby": "sw-perf-title" },
      h("div", { class: "sw-panel-head" },
        h("div", { class: "sw-panel-title-group" },
          h("h2", { class: "panel-title", id: "sw-perf-title", text: "Performance & active hierarchy" }),
          perfCountLabel
        ),
        h("div", { class: "sw-panel-controls" },
          perfWinSelect,
          showIdleBtn,
          collapseAllBtn,
          expandAllBtn
        )
      ),
      perfTableMount
    );

    // Operational first: the live cards lead the page. Phones keep the analytical
    // panels behind a disclosure (swarm.css reorders with `order`); desktop shows all.
    const liveNote = h("div", { class: "sw-live-note" });
    const analyticsToggle = h("button", {
      type: "button",
      class: "btn sm sw-analytics-toggle",
      "aria-expanded": "false",
      "aria-controls": "sw-panel-tl sw-panel-perf",
      onclick: () => setAnalyticsOpen(!rootEl.classList.contains("analytics-open")),
    });

    // Assemble page
    rootEl.append(chipsSlot, tlPanel, perfPanel, analyticsToggle,
      h("section", { class: "panel sw-live-section", "aria-label": "Live sessions" }, liveNote, streamDetailsMount));

    const skTl = V2.ui.skeleton(tlWrap, 4, "table");
    const skPerf = V2.ui.skeleton(perfTableMount, 6, "table");
    const skLive = V2.ui.skeleton(liveNote, 2, "cards");
    setAnalyticsOpen(loadBool(ANALYTICS_OPEN_KEY, false));

    function setAnalyticsOpen(open) {
      rootEl.classList.toggle("analytics-open", open);
      saveBool(ANALYTICS_OPEN_KEY, open);
      analyticsToggle.setAttribute("aria-expanded", String(open));
      analyticsToggle.textContent = open ? "Hide Trace & Profiler ▾" : "Trace & Profiler ▸";
      // The SVG is laid out at zero width while its panel is hidden: redraw on reveal.
      if (open && tlData) drawTimeline();
    }

    /* ── Helper functions for state & focus ──────────────────────────────── */

    function setAllCollapsed(collapsed) {
      if (!hierData) return;
      collapsedProjects.clear();
      collapsedBosses.clear();
      if (collapsed) {
        for (const p of hierData.projects || []) {
          collapsedProjects.add(p.name);
          for (const b of p.bosses || []) collapsedBosses.add(b.session_id);
        }
      }
      saveSet(COLLAPSED_PROJ_KEY, collapsedProjects);
      saveSet(COLLAPSED_BOSS_KEY, collapsedBosses);
      renderPerformanceAndCards();
      drawTimeline();
    }

    function toggleBossCollapse(sessionId) {
      if (collapsedBosses.has(sessionId)) collapsedBosses.delete(sessionId);
      else collapsedBosses.add(sessionId);
      saveSet(COLLAPSED_BOSS_KEY, collapsedBosses);
      renderPerformanceAndCards();
      drawTimeline();
    }

    function toggleProjectCollapse(projName) {
      if (collapsedProjects.has(projName)) collapsedProjects.delete(projName);
      else collapsedProjects.add(projName);
      saveSet(COLLAPSED_PROJ_KEY, collapsedProjects);
      renderPerformanceAndCards();
    }

    function agentKey(agent, bossSessionId) {
      if (agent.kind === "swarm" || agent.kind === "script") return agent.node_id || "worker:" + (agent.pipeline_id || "") + ":" + agent.id;
      return agent.kind === "subagent" ? (agent.node_id || bossSessionId + "|" + (agent.agent_id || agent.id)) : agent.session_id;
    }

    /** Pre-merge key form for swarm/script workers — stable across the node_id merge. */
    function workerFallbackKey(agent) {
      return "worker:" + (agent.pipeline_id || "") + ":" + agent.id;
    }

    /** Every id form that should resolve to this agent (alias across the key change). */
    function agentKeyForms(agent, bossSessionId) {
      const forms = [agentKey(agent, bossSessionId), agent.id, agent.agent_id];
      if (agent.kind === "swarm" || agent.kind === "script") forms.push(workerFallbackKey(agent));
      if (agent.kind === "subagent" && bossSessionId) forms.push(bossSessionId + "|" + (agent.agent_id || agent.id));
      return forms.filter(Boolean);
    }

    /** Resolve any known id form to the agent's current canonical key so a highlight
     *  or open drawer bound to worker:<pipeline>:<id> survives the node_id merge. */
    function resolveAgentKey(target) {
      if (!target || !hierData) return target || null;
      for (const p of hierData.projects || []) {
        for (const b of p.bosses || []) {
          if (target === b.session_id || target === b.id || target === b.agent_id) return b.session_id;
          for (const c of b.children || []) {
            if (agentKeyForms(c, b.session_id).includes(target)) return agentKey(c, b.session_id);
          }
        }
        for (const o of p.orphans || []) {
          if (agentKeyForms(o, "").includes(target)) return agentKey(o, "");
        }
      }
      return target;
    }

    /** Move keyed per-agent state across the worker key change and record the alias
     *  so focus keys built on the old form can still be restored after a rebuild. */
    function migrateKeyedState() {
      if (!hierData) return;
      const move = (oldKey, newKey) => {
        if (!oldKey || oldKey === newKey) return;
        keyAliases.set(oldKey, newKey);
        for (const map of [thinkingLogs, thinkingOnByCard, streamPositions]) {
          if (map.has(oldKey) && !map.has(newKey)) map.set(newKey, map.get(oldKey));
        }
      };
      for (const p of hierData.projects || []) {
        for (const b of p.bosses || []) {
          for (const c of b.children || []) {
            if (c.kind === "swarm" || c.kind === "script") move(workerFallbackKey(c), agentKey(c, b.session_id));
          }
        }
        for (const o of p.orphans || []) {
          if (o.kind === "swarm" || o.kind === "script") move(workerFallbackKey(o), agentKey(o, ""));
        }
      }
    }

    function resolveFocusKey(key) {
      if (!key) return key;
      let out = key;
      for (const [oldKey, newKey] of keyAliases) {
        if (out.includes(oldKey)) out = out.split(oldKey).join(newKey);
      }
      return out;
    }

    function timelineAgentKey(agent) {
      if (agent.is_boss) return agent.session_id;
      return agent.key || (agent.session_id && agent.agent_id ? agent.session_id + "|" + agent.agent_id : agent.agent_id);
    }

    function selectedKey() {
      return resolveAgentKey(ctx.params.agent || ctx.params.target || ctx.params.session);
    }

    function scrollHighlightedCard() {
      if (!highlightPending) return;
      const selected = selectedKey();
      const card = Array.from(streamDetailsMount.querySelectorAll(".sw-ev-card[data-agent-key]"))
        .find((node) => node.dataset.agentKey === selected);
      if (!card) return;
      highlightPending = false;
      card.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "nearest" });
    }

    function applyHighlight() {
      const selected = selectedKey();
      for (const card of streamDetailsMount.querySelectorAll(".sw-ev-card[data-agent-key]")) {
        const match = Boolean(selected && card.dataset.agentKey === selected);
        card.classList.toggle("is-highlighted", match);
        if (match) card.setAttribute("aria-current", "true");
        else card.removeAttribute("aria-current");
      }
      for (const row of perfTableMount.querySelectorAll("tbody tr[data-key]")) {
        const match = Boolean(selected && row.dataset.key === selected);
        row.classList.toggle("is-highlighted", match);
        if (match) row.setAttribute("aria-current", "true");
        else row.removeAttribute("aria-current");
      }
      scrollHighlightedCard();
    }

    function setHighlightedAgent(id) {
      const next = id && selectedKey() !== id ? id : null;
      ctx.setParams({ agent: next, target: null, session: null }, { replace: false });
      ctx.announce(next ? "Highlighted agent" : "Agent highlight cleared");
      highlightPending = Boolean(next);
      if (next && hierData) {
        for (const p of hierData.projects || []) {
          for (const b of p.bosses || []) {
            if (b.session_id === next) collapsedProjects.delete(p.name);
            if ((b.children || []).some((c) => agentKey(c, b.session_id) === next)) {
              collapsedProjects.delete(p.name);
              collapsedBosses.delete(b.session_id);
            }
          }
          if ((p.orphans || []).some((o) => agentKey(o, "") === next)) collapsedProjects.delete(p.name);
        }
        saveSet(COLLAPSED_PROJ_KEY, collapsedProjects);
        saveSet(COLLAPSED_BOSS_KEY, collapsedBosses);
      }
      renderPerformanceAndCards();
      drawTimeline();
      applyHighlight();
    }

    function renderFilterChips() {
      const list = [];
      if (ctx.params.q) list.push({ key: "q", label: "Filter: " + ctx.params.q });
      if (showAllIdle) list.push({ key: "all", label: "Showing idle agents" });
      chipsSlot.hidden = list.length === 0;
      V2.ui.chips(
        chipsSlot,
        list,
        (key) => {
          if (key === "all") {
            showAllIdle = false;
            showIdleBtn.textContent = "Show idle";
            showIdleBtn.setAttribute("aria-pressed", "false");
          }
          ctx.setParams({ [key]: null }, { replace: false });
          renderFilterChips();
          renderPerformanceAndCards();
          drawTimeline();
        },
        list.length > 1
          ? () => {
              showAllIdle = false;
              showIdleBtn.textContent = "Show idle";
              showIdleBtn.setAttribute("aria-pressed", "false");
              ctx.setParams({ q: null, all: null }, { replace: false });
              renderFilterChips();
              renderPerformanceAndCards();
              drawTimeline();
            }
          : null
      );
    }

    /* ── Data Fetching ───────────────────────────────────────────────────── */

    async function fetchTimelineData(explicitSince, explicitUntil) {
      const { since, until } = explicitSince != null ? { since: explicitSince, until: explicitUntil } : viewRange();
      const pad = until - since;
      const seq = ++tlSeq;
      try {
        const d = await V2.api.get("/api/timeline", {
          since: (since - pad).toFixed(2),
          until: (until + pad).toFixed(2),
        });
        if (!mounted || seq !== tlSeq) return;
        tlData = d;
        skTl.cancel();
        drawTimeline();
      } catch (e) {
        if (!mounted || seq !== tlSeq) return;
        skTl.cancel();
        if (!tlData) {
          tlWrap.textContent = "";
          V2.ui.error(tlWrap, {
            what: "Couldn't load timeline spans",
            why: e.message,
            onRetry: () => fetchTimelineData(),
          });
        }
      }
    }

    async function refreshAll(forcePerf) {
      const now = Date.now() / 1000;
      const needPerf = forcePerf || !firstLoadDone || now - perfFetchedAt >= 10;
      if (needPerf) perfFetchedAt = now;

      const [hierRes, perfRes, tlRes] = await Promise.allSettled([
        V2.api.get("/api/hierarchy"),
        needPerf
          ? V2.api.get("/api/profiler", { since: (now - perfWindowS).toFixed(2), until: now.toFixed(2) })
          : Promise.resolve(null),
        rangeEnd === null
          ? (function () {
              const { since, until } = viewRange();
              const pad = until - since;
              const seq = ++tlSeq;
              return V2.api.get("/api/timeline", {
                since: (since - pad).toFixed(2),
                until: (until + pad).toFixed(2),
              }).then((d) => ({ seq, d }));
            })()
          : Promise.resolve(null),
      ]);

      skTl.cancel();
      skPerf.cancel();
      skLive.cancel();

      if (!mounted) return;

      if (perfRes.status === "fulfilled" && perfRes.value) {
        const agents = perfRes.value.agents || [];
        const map = {};
        for (const a of agents) map[a.key] = a;
        perfByKey = map;
      }

      if (tlRes.status === "fulfilled" && tlRes.value) {
        if (tlRes.value.seq === tlSeq) {
          tlData = tlRes.value.d;
        }
      }

      if (hierRes.status === "rejected") {
        if (!hierData) {
          const error = {
            what: "Couldn't load swarm hierarchy",
            why: hierRes.reason ? hierRes.reason.message : "Request failed",
            onRetry: () => refreshAll(true),
          };
          perfTableMount.textContent = "";
          V2.ui.error(perfTableMount, error);
          liveNote.textContent = "";
          V2.ui.error(liveNote, error);
          liveNote.hidden = false;
        }
        throw hierRes.reason;
      }

      hierData = hierRes.value;
      firstLoadDone = true;
      ctx.setFreshness(Date.now() / 1000);

      updateHeaderCounts();
      renderFilterChips();
      drawTimeline();
      renderPerformanceAndCards();
      if (fullLog) refreshFullLogFromHierarchy();
      pollThinkingLogs();
    }

    function updateHeaderCounts() {
      const projects = (hierData && hierData.projects) || [];
      let totalAgents = 0;
      let activeAgents = 0;
      for (const p of projects) {
        for (const b of p.bosses || []) {
          totalAgents += 1 + (b.children ? b.children.length : 0);
          if (isLiveStatus(b.status) || b.running) activeAgents++;
          for (const c of b.children || []) {
            if (isLiveStatus(c.status) || c.running) activeAgents++;
          }
        }
        for (const o of p.orphans || []) {
          totalAgents++;
          if (isLiveStatus(o.status) || o.running) activeAgents++;
        }
      }
      activeCountChip.textContent = "";
      activeCountChip.append(
        V2.ui.status(
          activeAgents > 0 ? "running" : "idle",
          activeAgents + " active / " + totalAgents + " agents"
        )
      );
      perfCountLabel.textContent =
        projects.length + " project" + (projects.length === 1 ? "" : "s") +
        " · " + totalAgents + " agent" + (totalAgents === 1 ? "" : "s") +
        " · " + activeAgents + " active";
    }

    /* ── 1. Timeline SVG Rendering ───────────────────────────────────────── */

    function drawTimeline() {
      if (!tlWrap.contains(tlSvg)) {
        tlWrap.textContent = "";
        tlWrap.append(tlSvg, tlTooltip);
      }
      const W = Math.max(320, tlWrap.clientWidth || 860);
      const isNarrow = W < 520;
      const TL = {
        label: timelineLabelWidth(W),
        rowH: 26,
        subH: 22,
        headH: 22,
        axisH: 24,
        pad: 10,
      };
      const { since, until } = viewRange();
      const plotW = Math.max(80, W - TL.label - TL.pad);
      const xOf = (t) => TL.label + ((t - since) / Math.max(1, until - since)) * plotW;

      tlRangeMeta.textContent =
        (rangeEnd === null ? "live · " : "paused · ") +
        fmtClock(since, true) + " → " + (rangeEnd === null ? "now" : fmtClock(until, true));

      let agents = (tlData && tlData.agents) ? tlData.agents.slice() : [];
      const highlighted = selectedKey();
      const query = (ctx.params.q || "").trim().toLowerCase();

      if (query) {
        agents = agents.filter((a) =>
          (a.label || "").toLowerCase().includes(query) ||
          (a.project || "").toLowerCase().includes(query) ||
          (a.role || "").toLowerCase().includes(query) ||
          (a.agent_id || "").toLowerCase().includes(query)
        );
      }

      const allSpans = ((tlData && tlData.spans) || []).filter((s) => s.end >= since && s.start <= until);
      const visibleAgentKeys = new Set(agents.map((a) => a.key));
      const spans = allSpans.filter((s) => visibleAgentKeys.has(s.agent));

      tlSpanBadge.textContent =
        V2.fmt.num(spans.length) + " span" + (spans.length === 1 ? "" : "s") +
        " in " + V2.fmt.dur(until - since) +
        (tlData && tlData.truncated ? " (longest shown)" : "");

      // Build rows grouped by project -> boss -> subagents
      const kidCount = {};
      for (const a of agents) {
        if (!a.is_boss) kidCount[a.session_id] = (kidCount[a.session_id] || 0) + 1;
      }
      const visibleAgents = agents.filter((a) => a.is_boss || !collapsedBosses.has(a.session_id));

      const rows = [];
      let lastProj = null;
      let childIdx = 0;
      for (const a of visibleAgents) {
        if (a.project !== lastProj) {
          rows.push({ head: a.project || "unknown" });
          lastProj = a.project;
        }
        childIdx = a.is_boss ? 0 : childIdx + 1;
        rows.push({ agent: a, idx: childIdx });
      }

      let y = TL.axisH;
      const rowByKey = {};
      for (const r of rows) {
        r.y = y;
        if (r.agent) rowByKey[r.agent.key] = r;
        const hRow = r.head ? TL.headH : (r.agent.is_boss ? TL.rowH : TL.subH);
        y += hRow;
        r.h = hRow;
      }
      const H = Math.max(y + 8, 96);

      // SVG defs: accessible patterns so colour never carries meaning alone
      let out = `<defs>
        <pattern id="pat-think" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
          <rect width="6" height="6" fill="var(--bg-sunken)"/>
          <line x1="0" y1="0" x2="0" y2="6" stroke="var(--text-3)" stroke-width="2"/>
        </pattern>
        <pattern id="pat-bash" width="5" height="5" patternUnits="userSpaceOnUse">
          <rect width="5" height="5" fill="var(--ok)" fill-opacity="0.22"/>
          <line x1="0" y1="0" x2="0" y2="5" stroke="var(--ok)" stroke-width="2"/>
        </pattern>
        <pattern id="pat-delegate" width="6" height="6" patternUnits="userSpaceOnUse">
          <rect width="6" height="6" fill="var(--warn)" fill-opacity="0.2"/>
          <path d="M 0,0 L 6,6 M 6,0 L 0,6" stroke="var(--warn)" stroke-width="1.2"/>
        </pattern>
        <pattern id="pat-running" width="6" height="6" patternUnits="userSpaceOnUse">
          <rect width="6" height="6" fill="var(--accent-weak)"/>
          <circle cx="3" cy="3" r="1.5" fill="var(--accent)"/>
        </pattern>
      </defs>`;

      // Axis ticks + grid lines
      const step = niceStep(until - since);
      const firstTick = Math.ceil(since / step) * step;
      for (let t = firstTick; t <= until; t += step) {
        const tx = xOf(t);
        if (tx >= TL.label && tx <= W - TL.pad) {
          out += `<line x1="${tx.toFixed(1)}" y1="${TL.axisH - 4}" x2="${tx.toFixed(1)}" y2="${H}" stroke="var(--line)" stroke-dasharray="2 2"/>`;
          out += `<text x="${tx.toFixed(1)}" y="15" fill="var(--text-3)" font-size="11" text-anchor="middle">${V2.esc(fmtClock(t, step < 60))}</text>`;
        }
      }

      // Lanes
      for (const r of rows) {
        if (r.head) {
          out += `<rect x="0" y="${r.y}" width="${W}" height="${r.h}" fill="var(--bg-sunken)"/>`;
          out += `<text x="8" y="${r.y + 15}" fill="var(--text-2)" font-size="12" font-weight="600">${V2.esc(r.head)}</text>`;
        } else {
          const a = r.agent;
          const laneKey = timelineAgentKey(a);
          const isHighlighted = highlighted && laneKey === highlighted;
          if (isHighlighted) {
            out += `<rect x="0" y="${r.y}" width="${W}" height="${r.h}" fill="var(--accent-weak)" stroke="var(--accent)" stroke-width="1"/>`;
          } else if (!a.is_boss) {
            out += `<rect x="0" y="${r.y}" width="${W}" height="${r.h}" fill="var(--bg-canvas)" fill-opacity="0.6"/>`;
          }

          const maxChars = isNarrow ? 12 : (TL.label >= 300 ? 40 : 20);
          const rawName = String(a.label || a.role || a.agent_id || "");
          const fullName = String(a.title || a.label || a.role || a.agent_id || "");
          const dispName = rawName.length > maxChars ? rawName.slice(0, maxChars - 1) + "…" : rawName;

          if (a.is_boss) {
            const kids = kidCount[a.session_id] || 0;
            const shut = collapsedBosses.has(a.session_id);
            out += `<g class="sw-tl-lane-label${isHighlighted ? " is-highlighted" : ""}" data-agent-focus="${V2.esc(a.session_id)}" data-focus-key="lane:${V2.esc(a.session_id)}" tabindex="0" role="button" aria-label="Highlight boss ${V2.esc(fullName)}" aria-pressed="${Boolean(isHighlighted)}" data-full-name="${V2.esc(fullName)}">
              <text x="8" y="${r.y + r.h / 2 + 4}" fill="var(--text)" font-size="12" font-weight="600">● ${V2.esc(dispName)}</text>
            </g>`;
            if (kids > 0 && !isNarrow) {
              out += `<g class="sw-tl-kid-toggle" data-boss-toggle="${V2.esc(a.session_id)}" data-focus-key="lane-toggle:${V2.esc(a.session_id)}" tabindex="0" role="button" aria-label="${shut ? "Expand" : "Collapse"} ${kids} children">
                <rect x="${TL.label - 44}" y="${r.y + 4}" width="38" height="${r.h - 8}" rx="4" fill="var(--bg-sunken)" stroke="var(--line)"/>
                <text x="${TL.label - 25}" y="${r.y + r.h / 2 + 4}" fill="var(--text-2)" font-size="11" text-anchor="middle">${shut ? "▸" : "▾"} ${kids}</text>
              </g>`;
            }
          } else {
            out += `<path d="M 14 ${r.y - 2} V ${r.y + r.h / 2} H 24" stroke="var(--line)" fill="none"/>`;
            out += `<g class="sw-tl-lane-label${isHighlighted ? " is-highlighted" : ""}" data-agent-focus="${V2.esc(laneKey)}" data-focus-key="lane:${V2.esc(laneKey)}" tabindex="0" role="button" aria-label="Highlight worker ${V2.esc(fullName)}" aria-pressed="${Boolean(isHighlighted)}" data-full-name="${V2.esc(fullName)}">
              <text x="28" y="${r.y + r.h / 2 + 4}" fill="var(--text-2)" font-size="11">${r.idx}. ${V2.esc(dispName)}</text>
            </g>`;
          }
          out += `<line x1="${TL.label}" y1="${r.y + r.h}" x2="${W}" y2="${r.y + r.h}" stroke="var(--line)" stroke-opacity="0.6"/>`;
        }
      }

      // Vertical separator between labels and plot
      out += `<line x1="${TL.label}" y1="0" x2="${TL.label}" y2="${H}" stroke="var(--line)"/>`;

      // Spans
      spans.forEach((s, idx) => {
        const r = rowByKey[s.agent];
        if (!r) return;
        const x1 = Math.max(TL.label, xOf(s.start));
        const x2 = Math.min(W - TL.pad, xOf(s.end));
        if (x2 < TL.label || x1 > W - TL.pad) return;
        const w = Math.max(3, x2 - x1);
        const inset = r.agent.is_boss ? 4 : 3;
        const bh = r.h - inset * 2;
        const by = r.y + inset;
        const meta = SPAN_META[s.kind] || SPAN_META.tools;
        const fillAttr = meta.pat !== "none" ? meta.pat : meta.fill;
        const durSec = Math.max(0, s.end - s.start);

        out += `<g class="sw-span-bar" data-span-idx="${idx}" data-focus-key="span:${V2.esc(s.event_id || s.id || [s.agent, s.start, s.end, s.tool || s.kind].join("|"))}" tabindex="0" role="button" aria-label="${V2.esc(meta.label + (s.tool ? " " + s.tool : "") + ", duration " + V2.fmt.dur(durSec) + ", started " + fmtClock(s.start, true))}">
          <rect x="${x1.toFixed(1)}" y="${by}" width="${w.toFixed(1)}" height="${bh}" rx="2" fill="${fillAttr}" stroke="${meta.stroke}" stroke-width="1"/>`;
        if (w >= 34) {
          const tag = s.tool ? s.tool.slice(0, 8) : meta.short;
          const textFill = s.kind === "tools" ? "var(--on-accent)" : "var(--text)";
          out += `<text x="${(x1 + 4).toFixed(1)}" y="${by + bh / 2 + 3.5}" fill="${textFill}" font-size="10" font-family="var(--font-mono)" pointer-events="none">${V2.esc(tag)}</text>`;
        }
        out += `</g>`;
      });

      // Live "now" marker line
      if (rangeEnd === null) {
        const nx = xOf(until);
        out += `<line x1="${nx.toFixed(1)}" y1="${TL.axisH - 4}" x2="${nx.toFixed(1)}" y2="${H}" stroke="var(--error)" stroke-dasharray="3 2"/>`;
      }

      if (!visibleAgents.length || !spans.length) {
        const msg = query
          ? "No activity spans match the search in this time range."
          : "No active agent recorded tool calls in the last " + V2.fmt.dur(until - since) + ".";
        out += `<text x="${TL.label + plotW / 2}" y="${H / 2 + 8}" fill="var(--text-3)" font-size="13" text-anchor="middle">${V2.esc(msg)}</text>`;
      }

      const focusKey = tlSvg.contains(document.activeElement) ? document.activeElement.getAttribute("data-focus-key") : null;
      tlSvg.setAttribute("viewBox", `0 0 ${W} ${H}`);
      tlSvg.setAttribute("height", String(H));
      tlSvg.innerHTML = out;
      if (focusKey) Array.from(tlSvg.querySelectorAll("[data-focus-key]"))
        .find((node) => node.getAttribute("data-focus-key") === focusKey)?.focus({ preventScroll: true });

      // Wire interactive span events (hover/focus tooltip + click inspector drawer)
      tlSvg.querySelectorAll("[data-span-idx]").forEach((node) => {
        const idx = Number(node.getAttribute("data-span-idx"));
        const s = spans[idx];
        if (!s) return;
        const showTip = () => showSpanTooltip(s, node);
        const hideTip = () => { tlTooltip.hidden = true; };
        node.addEventListener("mouseenter", showTip);
        node.addEventListener("focus", showTip);
        node.addEventListener("mouseleave", hideTip);
        node.addEventListener("blur", hideTip);
        node.addEventListener("click", (ev) => {
          ev.stopPropagation();
          openSpanInspector(s);
        });
        node.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            openSpanInspector(s);
          }
        });
      });

      tlSvg.querySelectorAll("[data-boss-toggle]").forEach((node) => {
        const sid = node.getAttribute("data-boss-toggle");
        const act = (ev) => { ev.stopPropagation(); toggleBossCollapse(sid); };
        node.addEventListener("click", act);
        node.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); act(ev); }
        });
      });

      tlSvg.querySelectorAll("[data-agent-focus]").forEach((node) => {
        const aid = node.getAttribute("data-agent-focus");
        const act = (ev) => { ev.stopPropagation(); setHighlightedAgent(aid); };
        node.addEventListener("click", act);
        node.addEventListener("keydown", (ev) => {
          if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); act(ev); }
        });
      });
    }

    function showSpanTooltip(s, targetEl) {
      const meta = SPAN_META[s.kind] || SPAN_META.tools;
      const dur = Math.max(0, s.end - s.start);
      tlTooltip.textContent = "";
      tlTooltip.append(
        h("div", { class: "sw-tip-head" },
          h("strong", { text: meta.label }),
          s.tool ? h("span", { class: "mono", text: " · " + s.tool }) : null
        ),
        h("div", { class: "sw-tip-row num", text: "Duration: " + fmtMsShort(dur * 1000) }),
        h("div", { class: "sw-tip-row num", text: "Start: " + fmtClock(s.start, true) }),
        h("div", { class: "sw-tip-hint", text: "Click or press Enter to inspect tool call" })
      );
      placeTooltip(targetEl);
    }

    function placeTooltip(targetEl) {
      tlTooltip.hidden = false;
      const wrapRect = tlWrap.getBoundingClientRect();
      const boxRect = targetEl.getBoundingClientRect();
      const tipW = tlTooltip.offsetWidth || 210;
      let left = boxRect.left - wrapRect.left + boxRect.width / 2 - tipW / 2;
      left = Math.max(8, Math.min(wrapRect.width - tipW - 8, left));
      let top = boxRect.top - wrapRect.top - (tlTooltip.offsetHeight || 68) - 6;
      if (top < 4) top = boxRect.bottom - wrapRect.top + 6;
      tlTooltip.style.left = Math.round(left) + "px";
      tlTooltip.style.top = Math.round(top) + "px";
    }

    function findMatchingEventId(span) {
      if (span.event_id || span.id) return span.event_id || span.id;
      if (!hierData) return null;
      const allNodes = [];
      for (const p of hierData.projects || []) {
        for (const b of p.bosses || []) {
          allNodes.push(b);
          for (const c of b.children || []) allNodes.push(c);
        }
        for (const o of p.orphans || []) allNodes.push(o);
      }
      const owner = allNodes.find((n) => (n.id || n.node_id) === span.agent);
      if (!owner || !owner.events || !owner.events.length) return null;
      let best = null;
      let bestDiff = Infinity;
      for (const ev of owner.events) {
        const d = Math.min(Math.abs(ev.ts - span.end), Math.abs(ev.ts - span.start));
        if (d < bestDiff && (!span.tool || ev.tool_name === span.tool)) {
          bestDiff = d;
          best = ev;
        }
      }
      if (best && bestDiff < 15) return best.id;
      return owner.events[0] ? owner.events[0].id : null;
    }

    function openSpanInspector(span) {
      const evId = findMatchingEventId(span);
      if (evId != null) {
        inspectEventById(evId, span);
      } else {
        const meta = SPAN_META[span.kind] || SPAN_META.tools;
        const body = h("div", { class: "sw-inspector-content" },
          h("div", { class: "sw-kv-grid" },
            kvRow("Activity", meta.label + " (" + meta.short + ")"),
            kvRow("Tool", span.tool || "—", true),
            kvRow("Agent key", span.agent, true),
            kvRow("Start", V2.fmt.abs(span.start) + " (" + V2.fmt.rel(span.start) + ")"),
            kvRow("Duration", fmtMsShort((span.end - span.start) * 1000))
          ),
          h("p", { class: "secondary", style: "margin-top:var(--s3)", text: "Detailed tool payload is only recorded on PreToolUse / PostToolUse hook events." })
        );
        V2.ui.drawer({
          title: meta.label + (span.tool ? " · " + span.tool : ""),
          content: body,
        });
      }
    }

    /* ── Tool-Call Inspector Drawer via /api/event?id= ───────────────────── */

    async function inspectEventById(eventId, fallbackSpan) {
      const container = h("div", { class: "sw-inspector-content" });
      const sk = V2.ui.skeleton(container, 5, "text");
      const drawer = V2.ui.drawer({
        title: "Tool call #" + eventId,
        content: container,
      });

      try {
        const ev = await V2.api.get("/api/event", { id: Number(eventId) });
        sk.cancel();
        container.textContent = "";

        const agentLabel = findAgentLabel(ev.session_id, ev.agent_id) || ev.role || ev.agent_id || "unknown";
        const headerEl = document.querySelector(".v2-drawer-title");
        if (headerEl) {
          headerEl.textContent = "Tool call #" + ev.id + " · " + (ev.tool_name || ev.event_type);
        }

        let wrapped = true;
        const formattedInput = formatPayload(ev.tool_input, "(empty)");
        const formattedOutput = formatPayload(ev.tool_output, "(no output captured)");
        const inputPre = h("pre", { class: "sw-code-pre", text: formattedInput });
        const outputPre = h("pre", { class: "sw-code-pre", text: formattedOutput });
        const wrapBtn = h("button", {
          type: "button", class: "btn ghost sm", "aria-pressed": "true", text: "Wrap: on",
          onclick: () => {
            wrapped = !wrapped;
            wrapBtn.textContent = wrapped ? "Wrap: on" : "Wrap: off";
            wrapBtn.setAttribute("aria-pressed", String(wrapped));
            inputPre.classList.toggle("is-nowrap", !wrapped);
            outputPre.classList.toggle("is-nowrap", !wrapped);
          },
        });

        container.append(
          h("div", { class: "sw-kv-grid" },
            kvRow("Agent", agentLabel),
            kvRow("Event type", ev.event_type || "—", true),
            kvRow("Tool", ev.tool_name || "—", true),
            kvRow("Project / CWD", ev.cwd || ev.source_app || "—", true),
            kvRow("Timestamp", V2.fmt.abs(ev.ts) + " (" + V2.fmt.rel(ev.ts) + ")"),
            kvRow("Duration", ev.duration_ms ? fmtMsShort(ev.duration_ms) : "—"),
            ev.is_loop ? kvRow("Loop warning", "Repeated identical tool input detected") : null
          ),
          h("div", { class: "sw-log-tools" }, wrapBtn, copyButton("Copy input", () => formattedInput), copyButton("Copy output", () => formattedOutput)),
          h("div", { class: "sw-code-section" },
            h("div", { class: "sw-code-label", text: "Input" }), inputPre
          ),
          h("div", { class: "sw-code-section" },
            h("div", { class: "sw-code-label", text: "Output" }), outputPre
          )
        );
      } catch (e) {
        sk.cancel();
        container.textContent = "";
        V2.ui.error(container, {
          what: "Couldn't load tool call #" + eventId,
          why: e.message,
          onRetry: () => {
            drawer.close();
            inspectEventById(eventId, fallbackSpan);
          },
        });
      }
    }

    function formatPayload(raw, empty) {
      if (!raw) return empty;
      if (typeof raw !== "string") return JSON.stringify(raw, null, 2);
      try { return JSON.stringify(JSON.parse(raw), null, 2); }
      catch { return raw; }
    }

    function copyButton(label, getText) {
      return h("button", { type: "button", class: "btn ghost sm", text: label,
        onclick: async () => {
          try {
            await navigator.clipboard.writeText(getText());
            ctx.toast(label.replace("Copy", "Copied"), { kind: "ok" });
          } catch {
            ctx.toast("Clipboard unavailable — select the text to copy", { kind: "error" });
          }
        },
      });
    }

    function kvRow(k, v, mono) {
      return h("div", { class: "sw-kv-row" },
        h("span", { class: "sw-kv-key", text: k }),
        h("span", { class: "sw-kv-val" + (mono ? " mono" : ""), text: String(v == null ? "—" : v) })
      );
    }

    function findAgentLabel(sessionId, agentId) {
      if (!hierData) return null;
      for (const p of hierData.projects || []) {
        for (const b of p.bosses || []) {
          if (b.session_id === sessionId && b.agent_id === agentId) return b.title || b.label || b.agent_id;
          for (const c of b.children || []) {
            if (c.session_id === sessionId && c.agent_id === agentId) return fullNameOf(c, c.label || c.role);
            if (c.node_id === sessionId + "|" + agentId) return fullNameOf(c, c.label || c.title);
          }
        }
      }
      return null;
    }

    /* ── Destructive Actions: Kill Worker & End Agent ─────────────────────── */

    async function confirmKillWorker(workerRow) {
      const id = String(workerRow.workerId || workerRow.id || "");
      const label = workerRow.label || workerRow.title || id;
      const pid = workerRow.pid;
      const ok = await ctx.confirm({
        title: "Kill worker " + id + "?",
        body:
          'Send SIGKILL to swarm worker "' + label + '"' +
          (pid ? " (PID " + pid + ")" : "") +
          " and its subprocesses. The worker terminates immediately and the runner hands the task to the next model in the pool.",
        confirmLabel: "Kill worker " + id,
        cancelLabel: "Keep running",
        danger: true,
      });
      if (!ok) return;
      try {
        const res = await V2.api.post("/api/worker/kill", {
          task_id: id,
          pipeline_id: workerRow.pipeline_id || undefined,
        });
        ctx.toast((res && res.message) || "Killed worker " + id, { kind: "ok" });
        refreshAll(true);
      } catch (e) {
        ctx.toast("Kill failed: " + e.message, { kind: "error" });
      }
    }

    async function confirmEndAgent(agentRow) {
      const sid = String(agentRow.session_id || "");
      const aid = String(agentRow.agent_id || "");
      const label = agentRow.label || aid || sid.slice(0, 8);
      const ok = await ctx.confirm({
        title: "End agent " + label + "?",
        body:
          'Mark agent "' + label + '" (' + aid + ") as ended in session " + sid.slice(0, 8) +
          ". It will be removed from active swarm views.",
        confirmLabel: "Kill worker " + (aid || label),
        cancelLabel: "Keep running",
        danger: true,
      });
      if (!ok) return;
      try {
        await V2.api.post("/api/agent/end", {
          session_id: sid,
          agent_id: aid,
          reason: "ended from dashboard v2",
        });
        ctx.toast("Ended agent " + label, { kind: "ok" });
        refreshAll(true);
      } catch (e) {
        ctx.toast("Could not end agent: " + e.message, { kind: "error" });
      }
    }

    /* ── 2. Performance Table (V2.ui.table) + Hierarchy Stream Cards ──────── */

    function computeTTFTMs(node, perf) {
      // Calculate first response / tool latency from earliest recorded events or first_seen
      const evs = node.events || [];
      if (evs.length >= 2 && node.first_seen) {
        const earliest = evs[evs.length - 1];
        const gapMs = (earliest.ts - node.first_seen) * 1000;
        if (gapMs > 0 && gapMs < 120000) return gapMs;
      }
      if (perf && perf.think_ms > 0 && (perf.events || node.event_count)) {
        const calls = Math.max(1, Math.floor((perf.events || node.event_count || 2) / 2));
        return Math.round(perf.think_ms / calls);
      }
      return null;
    }

    function buildAgentRows(projects) {
      const now = Date.now() / 1000;
      const query = (ctx.params.q || "").trim().toLowerCase();
      const highlighted = selectedKey();
      const rows = [];

      for (const p of projects) {
        const projCollapsed = collapsedProjects.has(p.name);
        for (const b of p.bosses || []) {
          const bossLive = isLiveStatus(b.status) || b.running;
          const anyChildLive = (b.children || []).some((c) => isLiveStatus(c.status) || c.running);
          if (!showAllIdle && !bossLive && !anyChildLive && b.session_id !== highlighted
            && !(b.children || []).some((c) => agentKey(c, b.session_id) === highlighted)) continue;

          const bPerf = perfByKey[b.id] || {};
          const bElapsedMs = bPerf.total_ms || (b.last_seen && b.first_seen ? Math.max(0, (b.last_seen - b.first_seen) * 1000) : 0);
          const bToolMs = (bPerf.bash_ms || 0) + (bPerf.tools_ms || 0) + (bPerf.delegate_ms || 0);
          const bThinkMs = bPerf.think_ms || 0;
          const bTtftMs = computeTTFTMs(b, bPerf);

          const bossRow = {
            id: b.session_id,
            perfKey: b.id,
            isBoss: true,
            indent: 0,
            project: p.name,
            projCollapsed,
            session_id: b.session_id,
            agent_id: b.agent_id,
            label: b.label || b.agent_id,
            model: b.model || "—", harness: b.harness,
            role: "boss",
            kind: "boss",
            elapsed: bElapsedMs,
            ttft: bTtftMs,
            toolTime: bToolMs,
            thinkTime: bThinkMs,
            calls: b.event_count || (b.events ? b.events.length : 0),
            status: b.status || "idle",
            running: Boolean(b.running),
            last_seen: b.last_seen,
            childCount: (b.children || []).length,
            bossCollapsed: collapsedBosses.has(b.session_id),
            raw: b,
            perf: bPerf,
            childrenRows: [],
          };

          for (const c of b.children || []) {
            const cLive = isLiveStatus(c.status) || c.running;
            if (!showAllIdle && !cLive && agentKey(c, b.session_id) !== highlighted) continue;

            const cKey = c.node_id || c.id;
            const cPerf = perfByKey[cKey] || {};
            const cElapsedMs = c.duration_ms || cPerf.total_ms || (c.last_seen && c.first_seen ? Math.max(0, (c.last_seen - c.first_seen) * 1000) : 0);
            const cToolMs = (cPerf.bash_ms || 0) + (cPerf.tools_ms || 0) + (cPerf.delegate_ms || 0);
            const cThinkMs = cPerf.think_ms || 0;
            const cTtftMs = computeTTFTMs(c, cPerf);

            const childRow = {
              id: agentKey(c, b.session_id),
              workerId: c.kind === "swarm" || c.kind === "script" ? c.id : null,
              pipeline_id: c.pipeline_id || null,
              pipeline: c.pipeline || null,
              pid: c.pid || null,
              worktree: c.worktree || null,
              worktree_exists: Boolean(c.worktree_exists),
              isBoss: false,
              indent: 1,
              project: p.name,
              session_id: b.session_id,
              agent_id: c.agent_id || (c.node_id ? c.node_id.split("|")[1] : c.id),
              label: c.label || c.title || c.role || c.id,
              title: c.title || c.label || "",
              model: c.model || "—", cli: c.cli, effort: c.effort,
              role: c.kind === "swarm" ? "swarm worker" : c.kind === "script" ? "script" : (c.role || "subagent"),
              kind: c.kind || "subagent",
              elapsed: cElapsedMs,
              ttft: cTtftMs,
              toolTime: cToolMs,
              thinkTime: cThinkMs,
              calls: c.event_count || (c.events ? c.events.length : 0),
              status: c.status || "idle",
              running: Boolean(c.running),
              last_seen: c.last_seen || now,
              raw: c,
              perf: cPerf,
            };
            bossRow.childrenRows.push(childRow);
          }

          rows.push(bossRow);
        }

        // Orphan workers without a boss
        for (const o of p.orphans || []) {
          const oLive = isLiveStatus(o.status) || o.running;
          if (!showAllIdle && !oLive && agentKey(o, "") !== highlighted) continue;
          const oKey = o.node_id || o.id;
          const oPerf = perfByKey[oKey] || {};
          rows.push({
            id: agentKey(o, ""),
            workerId: o.id,
            pipeline_id: o.pipeline_id || null,
            pipeline: o.pipeline || null,
            pid: o.pid || null,
            worktree: o.worktree || null,
            worktree_exists: Boolean(o.worktree_exists),
            isBoss: true,
            indent: 0,
            project: p.name,
            projCollapsed,
            session_id: o.launch_session || "",
            agent_id: o.agent_id || o.id,
            label: o.label || o.title || o.id,
            title: o.title || "",
            model: o.model || "—", cli: o.cli, effort: o.effort,
            role: o.kind === "script" ? "script" : "swarm worker",
            kind: o.kind || "swarm",
            elapsed: o.duration_ms || oPerf.total_ms || 0,
            ttft: computeTTFTMs(o, oPerf),
            toolTime: (oPerf.bash_ms || 0) + (oPerf.tools_ms || 0),
            thinkTime: oPerf.think_ms || 0,
            calls: o.event_count || 0,
            status: o.status || "running",
            running: isLiveStatus(o.status),
            last_seen: now,
            childCount: 0,
            bossCollapsed: false,
            raw: o,
            perf: oPerf,
            childrenRows: [],
          });
        }
      }

      // Sort bosses and their children only when the user asked for it (header click
      // or ?sort=); the default keeps the server's order so growing elapsed can't
      // reshuffle rows mid-read. Tree hierarchy stays intact: boss -> its subagents.
      if (sortSpec) {
        const cmp = (a, b) => {
          const k = sortSpec.key;
          const dir = sortSpec.dir === "asc" ? 1 : -1;
          let va = a[k];
          let vb = b[k];
          if (typeof va === "string" || typeof vb === "string") {
            return String(va || "").localeCompare(String(vb || "")) * dir;
          }
          return ((Number(va) || 0) - (Number(vb) || 0)) * dir;
        };
        rows.sort(cmp);
        for (const bRow of rows) bRow.childrenRows.sort(cmp);
      }
      const flat = [];
      for (const bRow of rows) {
        const matchBoss = !query || matchesSearch(bRow, query);
        const matchingKids = bRow.childrenRows.filter((c) => !query || matchesSearch(c, query));
        if (!matchBoss && !matchingKids.length) continue;

        flat.push(bRow);
        if (!bRow.bossCollapsed && !bRow.projCollapsed) {
          for (const cRow of (matchBoss ? bRow.childrenRows : matchingKids)) {
            flat.push(cRow);
          }
        }
      }
      return flat;
    }

    function matchesSearch(row, q) {
      return (
        String(row.label || "").toLowerCase().includes(q) ||
        String(row.project || "").toLowerCase().includes(q) ||
        String(row.model || "").toLowerCase().includes(q) ||
        String(row.role || "").toLowerCase().includes(q) ||
        String(row.agent_id || "").toLowerCase().includes(q)
      );
    }

    /** Remember the card the reader is on (highlighted, else topmost in view) and the
     *  window scroll, so the rebuild below — which empties the mount and collapses the
     *  page — can put them back instead of clamping the viewport to the boss log. */
    function captureScrollAnchor() {
      const y = window.scrollY || 0;
      const highlighted = selectedKey();
      const cards = Array.from(streamDetailsMount.querySelectorAll(".sw-ev-card[data-agent-key]"));
      const anchor = (highlighted && cards.find((node) => node.dataset.agentKey === highlighted))
        || cards.find((node) => node.getBoundingClientRect().bottom > 0);
      return { y, anchorKey: anchor ? anchor.dataset.agentKey : null,
        anchorTop: anchor ? anchor.getBoundingClientRect().top : 0 };
    }

    function restoreScrollAnchor(anchor) {
      if (!anchor || (anchor.anchorKey == null && !anchor.y)) return;
      if (anchor.anchorKey != null) {
        const want = resolveAgentKey(anchor.anchorKey);
        const card = Array.from(streamDetailsMount.querySelectorAll(".sw-ev-card[data-agent-key]"))
          .find((node) => node.dataset.agentKey === anchor.anchorKey
            || (want && node.dataset.agentKey === want));
        if (card) {
          const dy = card.getBoundingClientRect().top - anchor.anchorTop;
          if (Math.abs(dy) > 0.5) window.scrollTo(0, Math.max(0, (window.scrollY || 0) + dy));
          return;
        }
      }
      window.scrollTo(0, anchor.y);
    }

    function renderPerformanceAndCards() {
      if (!hierData) return;
      migrateKeyedState();
      const scrollAnchor = captureScrollAnchor();
      const projects = hierData.projects || [];
      const flatRows = buildAgentRows(projects);

      const columns = [
        {
          key: "label",
          label: "Agent / Project",
          render(row) {
            const cell = h("div", { class: "sw-agent-cell" + (row.indent ? " is-child" : " is-boss") });
            if (row.indent) {
              cell.append(h("span", { class: "sw-tree-branch", "aria-hidden": "true", text: "└─" }));
            } else if (row.childCount > 0) {
              cell.append(
                h("button", {
                  type: "button",
                  class: "sw-tree-toggle",
                  "aria-label": (row.bossCollapsed ? "Expand " : "Collapse ") + row.childCount + " subagents",
                  title: (row.bossCollapsed ? "Show " : "Hide ") + row.childCount + " children",
                  onclick: (ev) => {
                    ev.stopPropagation();
                    toggleBossCollapse(row.session_id);
                  },
                  text: (row.bossCollapsed ? "▸ " : "▾ ") + row.childCount,
                })
              );
            }
            const nameBtn = h("button", {
              type: "button",
              class: "sw-agent-link",
              title: fullNameOf(row.raw, row.label),
              "data-full-name": fullNameOf(row.raw, row.label),
              "data-focus-key": "perf-name:" + row.id,
              onclick: (ev) => {
                ev.stopPropagation();
                setHighlightedAgent(row.id);
              },
              text: row.label,
            });
            cell.append(nameBtn);
            if (row.raw?.depends_on?.length) cell.append(chip("deps: " + row.raw.depends_on.join(", ")));
            if (row.isBoss && row.project) {
              cell.append(h("span", { class: "sw-proj-tag", text: row.project }));
            }
            return cell;
          },
        },
        {
          key: "role",
          label: "Role",
          render(row) {
            return h("span", { class: "sw-role-tag", "data-kind": row.kind, text: row.role });
          },
        },
        {
          key: "model",
          label: "Model",
          mono: true,
          render(row) {
            const m = String(row.model || "—");
            return h("div", { class: "sw-identity" }, harnessBadge(row.harness), cliBadge(row.cli, row.kind),
              h("span", { class: "mono", text: m }), chip(row.effort));
          },
        },
        {
          key: "elapsed",
          label: "Elapsed (s)",
          align: "num",
          render(row) {
            return fmtMsShort(row.elapsed);
          },
        },
        {
          key: "ttft",
          label: "TTFT (ms)",
          align: "num",
          render(row) {
            return row.ttft != null ? fmtMsShort(row.ttft) : "—";
          },
        },
        {
          key: "toolTime",
          label: "Tool time",
          align: "num",
          render(row) {
            return fmtMsShort(row.toolTime);
          },
        },
        {
          key: "thinkTime",
          label: "Think time",
          align: "num",
          render(row) {
            return fmtMsShort(row.thinkTime);
          },
        },
        {
          key: "calls",
          label: "Calls",
          align: "num",
          render(row) {
            return V2.fmt.num(row.calls);
          },
        },
        {
          key: "status",
          label: "Status",
          render(row) {
            const st = mapV2State(row.status, row.running);
            return V2.ui.status(st, row.running ? "running" : (row.status || "idle"));
          },
        },
      ];

      const emptyState = ctx.params.q
        ? {
            title: "No agents match the search",
            body: 'Search "' + ctx.params.q + '" hid all rows.',
            actionLabel: "Clear search",
            onAction: () => {
              ctx.setParams({ q: null }, { replace: false });
              renderFilterChips();
              renderPerformanceAndCards();
              drawTimeline();
            },
          }
        : {
            title: "No active agents right now",
            body: "Boss sessions, subagents, and swarm workers appear here automatically when a Claude session or /santa:run pipeline makes tool calls.",
            actionLabel: !showAllIdle && projects.length ? "Show idle sessions" : "Open Chat",
            onAction: () => {
              if (!showAllIdle && projects.length) {
                showAllIdle = true;
                showIdleBtn.textContent = "Active only";
                showIdleBtn.setAttribute("aria-pressed", "true");
                ctx.setParams({ all: "1" }, { replace: true });
                renderPerformanceAndCards();
              } else {
                location.hash = "#/chat";
              }
            },
          };

      const perfFocusKey = perfTableMount.contains(document.activeElement) ? focusKeyOf(document.activeElement) : null;
      V2.ui.table(perfTableMount, {
        name: "swarm-perf",
        columns,
        rows: flatRows,
        rowKey: (r) => r.id,
        sort: sortSpec,
        onSort(key, nextDir) {
          sortSpec = { key, dir: nextDir };
          ctx.setParams({ sort: key + ":" + nextDir }, { replace: true });
          renderPerformanceAndCards();
        },
        onOpen(row) {
          setHighlightedAgent(row.id);
        },
        rowActions: [
          {
            label: "Highlight",
            onRun(row) {
              setHighlightedAgent(row.id);
            },
          },
          {
            label: "Kill / End",
            danger: true,
            onRun(row) {
              if (row.workerId && isLiveStatus(row.status)) {
                confirmKillWorker(row);
              } else if (row.session_id && row.agent_id) {
                confirmEndAgent(row);
              } else {
                ctx.toast("Agent is already stopped", { kind: "info" });
              }
            },
          },
        ],
        emptyState,
      });
      for (const row of perfTableMount.querySelectorAll("tbody tr[data-key]")) {
        row.dataset.focusKey = "perf-row:" + row.dataset.key;
        for (const action of row.querySelectorAll(".row-action")) {
          action.dataset.focusKey = "perf-action:" + action.textContent + ":" + row.dataset.key;
        }
      }
      for (const [index, sort] of Array.from(perfTableMount.querySelectorAll(".th-sort")).entries()) {
        sort.dataset.focusKey = "perf-sort:" + index;
      }
      const density = perfTableMount.querySelector(".v2-tablebar button");
      if (density) density.dataset.focusKey = "perf-density";
      restoreFocus(perfTableMount, perfFocusKey);
      renderProjectStreamBlocks(projects, emptyState);
      applyHighlight();
      restoreScrollAnchor(scrollAnchor);
    }

    /* ── Project Status Strips & Live Hook Event Streams ─────────────────── */

    function fetchProjectStatusIfNeeded(projName) {
      const now = Date.now();
      if (projStatusAt[projName] && now - projStatusAt[projName] < 60000) return;
      projStatusAt[projName] = now;
      V2.api.get("/api/project_status", { project: projName })
        .then((d) => {
          projStatusCache[projName] = d;
          const slot = streamDetailsMount.querySelector('[data-proj-status="' + CSS.escape(projName) + '"]');
          if (slot) {
            slot.textContent = "";
            slot.append(buildProjectStatusContent(projName));
          }
        })
        .catch(() => {
          projStatusAt[projName] = 0;
        });
    }

    function buildProjectStatusContent(projName) {
      fetchProjectStatusIfNeeded(projName);
      const frag = document.createDocumentFragment();
      const d = projStatusCache[projName];
      if (!d) {
        frag.append(h("span", { class: "sw-pchip", text: "Checking services…" }));
      } else {
        const wm = d.worker_memory || {};
        const sk = d.skills || {};
        const ci = d.code_index || {};
        frag.append(
          h("span", { class: "sw-pchip" },
            V2.ui.status(wm.ok ? "ok" : "error", wm.ok ? "Memory: " + (wm.memories || 0) : "Memory: offline")
          ),
          h("span", { class: "sw-pchip" },
            V2.ui.status(
              sk.injected ? "ok" : "idle",
              "Skills: " + (sk.injected || 0) + " injected · " + (sk.distinct || 0) + "/" + (sk.available != null ? sk.available : "?")
            )
          ),
          h("span", { class: "sw-pchip" },
            V2.ui.status(
              !ci.ok ? "error" : !ci.indexed ? "warn" : "ok",
              !ci.ok
                ? "Index: offline"
                : !ci.indexed
                  ? "Index: not indexed"
                  : "Index: " + V2.fmt.num(ci.files || 0) + " files · " + V2.fmt.num(ci.symbols || 0) + " symbols" + (ci.fresh === false ? " (stale)" : "")
            )
          )
        );
      }
      return frag;
    }

    function renderProjectStreamBlocks(projects, emptyState) {
      const streamFocusKey = streamDetailsMount.contains(document.activeElement) ? focusKeyOf(document.activeElement) : null;
      rememberStreams();
      streamDetailsMount.textContent = "";
      liveNote.textContent = "";
      const highlighted = selectedKey();
      const query = (ctx.params.q || "").trim().toLowerCase();

      const visibleProjects = projects.map((p) => {
        const bosses = (p.bosses || []).filter((b) => {
          const live = isLiveStatus(b.status) || b.running || (b.children || []).some((c) => isLiveStatus(c.status) || c.running);
          const selected = highlighted === b.session_id || (b.children || []).some((c) => agentKey(c, b.session_id) === highlighted);
          if (!showAllIdle && !live && !selected) return false;
          if (query) {
            const bMatch = (b.label || "").toLowerCase().includes(query) || p.name.toLowerCase().includes(query);
            const cMatch = (b.children || []).some((c) => (c.label || c.title || "").toLowerCase().includes(query));
            if (!bMatch && !cMatch) return false;
          }
          return true;
        });
        const orphans = (p.orphans || []).filter((o) => showAllIdle || isLiveStatus(o.status) || agentKey(o, "") === highlighted);
        return { name: p.name, bosses, orphans };
      }).filter((p) => p.bosses.length > 0 || p.orphans.length > 0);

      if (!visibleProjects.length) {
        // Phones with the analytical panels closed read this copy; elsewhere the table shows its own.
        liveNote.hidden = false;
        V2.ui.empty(liveNote, emptyState);
        return;
      }
      liveNote.hidden = true;

      for (const p of visibleProjects) {
        const shut = collapsedProjects.has(p.name);
        const totalKids = p.bosses.reduce((n, b) => n + (b.children ? b.children.length : 0), 0) + p.orphans.length;
        const liveCount =
          p.bosses.filter((b) => isLiveStatus(b.status) || b.running).length +
          p.bosses.reduce((n, b) => n + (b.children || []).filter((c) => isLiveStatus(c.status) || c.running).length, 0);

        const projHead = h("button", {
          type: "button",
          class: "sw-proj-head",
          "aria-expanded": String(!shut),
          "data-focus-key": "project:" + p.name,
          onclick: () => toggleProjectCollapse(p.name),
        },
          h("span", { class: "sw-caret", "aria-hidden": "true", text: shut ? "▸" : "▾" }),
          h("span", { class: "sw-proj-name", text: p.name }),
          h("span", { class: "caption num", text: p.bosses.length + " boss" + (p.bosses.length === 1 ? "" : "es") + (totalKids ? " · " + totalKids + " children" : "") }),
          V2.ui.status(liveCount > 0 ? "running" : "idle", liveCount > 0 ? liveCount + " active" : "idle")
        );

        const statusStrip = h("div", { class: "sw-proj-status", "data-proj-status": p.name });
        statusStrip.append(buildProjectStatusContent(p.name));

        const projBody = h("div", { class: "sw-proj-body", hidden: shut });
        if (!shut) {
          for (const b of p.bosses) {
            projBody.append(buildBossStreamCard(b));
          }
          if (p.orphans.length) {
            projBody.append(buildChildrenPipelines(p.orphans, ""));
          }
        }

        streamDetailsMount.append(
          h("div", { class: "sw-proj-block" }, projHead, statusStrip, projBody)
        );
      }
      restoreStreams();
      restoreFocus(streamDetailsMount, streamFocusKey);
    }

    function buildWaterfallBar(agentKey) {
      const a = perfByKey[agentKey];
      if (!a || !a.total_ms) {
        return h("div", { class: "sw-wf-row" },
          h("div", { class: "sw-wf-bar is-empty" }, h("span", { class: "caption", text: "No timed tool calls in window" })),
          h("span", { class: "sw-wf-total num caption", text: "—" })
        );
      }
      const segs = [
        ["think_ms", "think", "Think (THK)"],
        ["bash_ms", "bash", "Bash (BSH)"],
        ["tools_ms", "tools", "Tools (TLS)"],
        ["delegate_ms", "delegate", "Delegated (DLG)"],
      ];
      const bar = h("div", { class: "sw-wf-bar" });
      for (const [field, kind, label] of segs) {
        const ms = a[field] || 0;
        if (ms <= 0) continue;
        const pct = (ms / a.total_ms) * 100;
        const seg = h("div", {
          class: "sw-wf-seg",
          "data-kind": kind,
          style: "width:" + pct.toFixed(1) + "%",
          title: label + ": " + fmtMsShort(ms) + " (" + Math.round(pct) + "%)",
          text: pct >= 16 ? SPAN_META[kind].short + " " + fmtMsShort(ms) : "",
        });
        bar.append(seg);
      }
      return h("div", { class: "sw-wf-row" },
        bar,
        h("span", { class: "sw-wf-total num mono", text: fmtMsShort(a.total_ms) })
      );
    }

    function thinkingParams(agent, bossSessionId) {
      const worker = agent.kind === "swarm" || agent.kind === "script";
      const sessionId = worker ? (agent.launch_session || bossSessionId) : agent.kind === "subagent"
        ? bossSessionId : agent.session_id;
      if (!sessionId) return null;
      const params = { session_id: sessionId, limit: THINKING_LOG_LIMIT };
      if (agent.kind === "subagent") params.agent_id = agent.agent_id || agent.id;
      if (worker && agent.worktree) params.worktree = agent.worktree;
      if (worker && agent.pipeline_id && agent.id) Object.assign(params, { pipeline_id: agent.pipeline_id, task_id: agent.id });
      return params;
    }

    /** Providers that never write a Claude CLI transcript — polling is pointless. */
    function transcriptProvider(agent) {
      const m = String(agent.model || "");
      if (m.startsWith("agy/")) return "agy";
      if (m.startsWith("muse/")) return "muse";
      return null;
    }

    function thinkingUnavailableText(agent, state) {
      const provider = transcriptProvider(agent) || (state && state.provider);
      if (provider) return "Thinking is not available for " + provider + " workers (no Claude transcript)";
      if (state && state.unavailableReason && !state.unsupported) {
        return "No thinking log for this worker (" + state.unavailableReason + ")";
      }
      return null;
    }

    function logState(agent, bossSessionId) {
      const key = logKey(agent, bossSessionId);
      if (!thinkingLogs.has(key)) thinkingLogs.set(key, {
        entries: [], seen: new Set(), nextSince: null, lastAttempt: 0, inFlight: false,
        unavailableReason: null, unsupported: false, serial: 0,
      });
      return thinkingLogs.get(key);
    }

    function cardThinkingOn(key) {
      if (!thinkingOnByCard.has(key)) thinkingOnByCard.set(key, loadBool(THINKING_ON_KEY + "." + key, true));
      return thinkingOnByCard.get(key);
    }

    function thinkingToggle(agent, bossSessionId) {
      const key = logKey(agent, bossSessionId);
      const enabled = cardThinkingOn(key);
      return h("button", {
        type: "button", class: "btn ghost sm", "aria-pressed": String(enabled),
        "data-focus-key": "card-thinking:" + key,
        text: "Thinking: " + (enabled ? "on" : "off"),
        onclick: (ev) => {
          const next = !cardThinkingOn(key);
          thinkingOnByCard.set(key, next);
          saveBool(THINKING_ON_KEY + "." + key, next);
          ev.currentTarget.textContent = "Thinking: " + (next ? "on" : "off");
          ev.currentTarget.setAttribute("aria-pressed", String(next));
          refreshCardStream(key);
        },
      });
    }

    function mergedEntries(agent, bossSessionId, events, lines, includeThinking) {
      const state = logState(agent, bossSessionId);
      const tools = (events || []).map((event) => ({ ts: Number(event.ts) || 0, event }));
      const fromLog = state.entries.filter((entry) => entry.kind === "text" || (includeThinking && entry.kind === "thinking"));
      const merged = tools.concat(fromLog.map((entry) => ({ ts: entry.ts, entry })));
      merged.sort((a, b) => a.ts - b.ts || (a.event ? -1 : 1));
      // The task's own output tail always shows, including the runner's `jev → <name> (…)` lines.
      // It used to be a fallback for "no hook events yet", which hid Jev on any busy worker.
      if (lines && lines.length) {
        merged.push(...lines.map((line, index) => ({ line, index, ts: 0 })));
      }
      return merged;
    }

    function logEntryLine(entry, key, drawerLog) {
      const full = Boolean(drawerLog);
      const thinking = entry.kind === "thinking";
      const expandable = thinking || (full && entry.kind.startsWith("tool"));
      const expandKey = key + ":" + entry.id;
      const expanded = full ? drawerLog.expandAll !== drawerLog.exceptions.has(entry.id) : expandedThinking.has(expandKey);
      const label = thinking ? "thinking" : entry.kind === "text" ? "reply" : entry.kind.startsWith("tool") ? "tool" : entry.kind;
      const text = entry.text + (entry.truncated ? " …" : "");
      const button = h(full && !expandable ? "div" : "button", {
        type: full && !expandable ? null : "button", class: (full ? "sw-full-line" : "sw-ev-line") + " sw-agent-log-line" + (thinking ? " is-thinking" : ""),
        "data-focus-key": (full ? "full:" : "stream:") + expandKey,
        "aria-label": expandable ? label + ": " + entry.text.slice(0, 160) : null,
        "data-kind": entry.kind,
        "aria-expanded": expandable ? String(expanded) : null,
      },
        h("span", { class: "num mono sw-ev-time", text: fmtClock(entry.ts, true) }),
        h("span", { class: "sw-log-kind", text: label }),
        h("span", { class: "sw-log-text" + (expandable && !expanded ? " is-collapsed" : ""), text })
      );
      if (expandable) button.addEventListener("click", () => {
        const set = full ? drawerLog.exceptions : expandedThinking;
        const id = full ? entry.id : expandKey;
        if (set.has(id)) set.delete(id); else set.add(id);
        const open = button.getAttribute("aria-expanded") !== "true";
        button.setAttribute("aria-expanded", String(open));
        button.querySelector(".sw-log-text").classList.toggle("is-collapsed", !open);
      });
      return button;
    }

    async function readTranscript(params, state, cli) {
      const { pipeline_id, task_id, ...legacy } = params;
      if (!pipeline_id || state.legacyTranscript) return V2.api.get("/v2api/agent_log", legacy);
      try {
        return await V2.api.get("/v2api/agent_log", params);
      } catch (err) {
        // Older servers reject the two task selectors. Only fall back if the
        // worktree still identifies this worker (never read its boss by mistake).
        if (!legacy.worktree || err.status !== 400 || err.message !== "invalid agent_log parameters") throw err;
        if (cli === "pi") return { available: false, reason: "This dashboard server does not support Pi task transcripts" };
        state.legacyTranscript = true;
        return V2.api.get("/v2api/agent_log", legacy);
      }
    }

    async function fetchThinkingLog(agent, bossSessionId) {
      if (!mounted) return;
      const provider = transcriptProvider(agent);
      if (provider) {
        const providerState = logState(agent, bossSessionId);
        providerState.unsupported = true;
        providerState.provider = provider;
        return;
      }
      const params = thinkingParams(agent, bossSessionId);
      if (!params) return;
      const key = logKey(agent, bossSessionId);
      const state = logState(agent, bossSessionId);
      const now = Date.now();
      if (state.unsupported || state.inFlight || now - state.lastAttempt < THINKING_POLL_MS) return;
      state.lastAttempt = now;
      state.inFlight = true;
      if (state.nextSince != null) params.since = state.nextSince;
      try {
        const response = await readTranscript(params, state, agent.cli);
        if (!mounted) return;
        if (response.available === false) {
          state.unavailableReason = response.reason || "unavailable";
        } else if (response.available === true) {
          state.unavailableReason = null;
          for (const entry of response.entries || []) {
            if (!entry || !["thinking", "text", "tool_use"].includes(entry.kind)) continue;
            const ts = Number(entry.ts);
            if (!Number.isFinite(ts)) continue;
            const signature = JSON.stringify([ts, entry.kind, entry.text, entry.tool]);
            if (state.seen.has(signature)) continue;
            state.seen.add(signature);
            state.entries.push({ ...entry, ts, text: String(entry.text || ""), id: state.serial++ });
          }
          state.entries.sort((a, b) => a.ts - b.ts || a.id - b.id);
          if (state.entries.length > FULL_LOG_LIMIT) state.entries.splice(0, state.entries.length - FULL_LOG_LIMIT);
          if (response.next_since != null) state.nextSince = response.next_since;
        }
      } catch (err) {
        if (err.status === 404) state.unsupported = true;
      } finally {
        state.inFlight = false;
        if (mounted) {
          refreshCardStream(key);
          if (fullLog && fullLog.key === key) renderFullLog(fullLog);
        }
      }
    }

    function pollThinkingLogs() {
      if (!mounted || document.hidden) return;
      for (const card of streamDetailsMount.querySelectorAll(".sw-ev-card[data-agent-key]")) {
        if (card.closest("[hidden]")) continue;
        const bounds = card.getBoundingClientRect();
        if (bounds.bottom <= 0 || bounds.top >= window.innerHeight) continue;
        const found = findLogAgent(card.dataset.agentKey);
        if (found && (isLiveStatus(found.agent.status) || found.agent.running)) {
          fetchThinkingLog(found.agent, found.sessionId);
        }
      }
    }

    function refreshCardStream(key) {
      const card = Array.from(streamDetailsMount.querySelectorAll(".sw-ev-card[data-agent-key]"))
        .find((node) => node.dataset.agentKey === key);
      const found = card && findLogAgent(key);
      if (!found) return;
      const previous = card.querySelector(".sw-stream-wrap");
      if (!previous) return;
      const focusKey = previous.contains(document.activeElement) ? focusKeyOf(document.activeElement) : null;
      const list = previous.querySelector(".sw-ev-stream");
      if (list) streamPositions.set(key, {
        atBottom: list.scrollHeight - list.clientHeight - list.scrollTop < 32, top: list.scrollTop,
      });
      previous.replaceWith(buildEventStreamList(found.agent.events, found.agent.live_log, found.agent, found.sessionId));
      restoreStreams(key);
      restoreFocus(card, focusKey);
    }

    function eventLine(e, onClick, key) {
      const mark = e.event_type === "PreToolUse" ? "▸" : e.event_type === "PostToolUse" ? "✓" : "·";
      return h("button", {
        type: "button", class: "sw-ev-line" + (e.is_loop ? " is-loop" : ""),
        "data-event-id": String(e.id),
        "data-focus-key": "stream:" + key + ":tool:" + e.id,
        title: "Inspect " + (e.tool_name || e.event_type) + " (#" + e.id + ")",
        onclick: onClick,
      },
        h("span", { class: "num mono sw-ev-time", text: fmtClock(e.ts, true) }),
        h("span", { class: "sw-ev-mark", "data-type": e.event_type, text: mark }),
        h("strong", { class: "mono sw-ev-tool", text: e.tool_name || e.event_type }),
        h("span", { class: "mono sw-ev-input", text: String(e.tool_input || "").slice(0, 120) }),
        h("span", { class: "num mono sw-ev-dur", text: e.duration_ms ? fmtMsShort(e.duration_ms) : "" })
      );
    }

    function focusKeyOf(node) {
      const keyed = node?.closest("[data-focus-key]");
      return keyed && rootEl.contains(keyed) ? keyed.dataset.focusKey : null;
    }

    function restoreFocus(container, key) {
      if (!key) return;
      const want = resolveFocusKey(key);
      const target = Array.from(container.querySelectorAll("[data-focus-key]"))
        .find((node) => node.dataset.focusKey === want || node.dataset.focusKey === key);
      if (target && !target.hidden && !target.closest("[hidden]")) target.focus({ preventScroll: true });
    }

    function rememberStreams() {
      for (const list of streamDetailsMount.querySelectorAll(".sw-ev-stream[data-stream-key]")) {
        const atBottom = list.scrollHeight - list.clientHeight - list.scrollTop < 32;
        streamPositions.set(list.dataset.streamKey, { atBottom, top: list.scrollTop });
      }
    }

    function restoreStreams(onlyKey) {
      for (const list of streamDetailsMount.querySelectorAll(".sw-ev-stream[data-stream-key]")) {
        if (onlyKey && list.dataset.streamKey !== onlyKey) continue;
        const prev = streamPositions.get(list.dataset.streamKey);
        list.scrollTop = !prev || prev.atBottom ? list.scrollHeight : prev.top;
        list.dispatchEvent(new Event("scroll"));
      }
    }

    function buildEventStreamList(events, liveLog, agent, sessionId) {
      const key = logKey(agent, sessionId);
      const list = h("div", { class: "sw-ev-stream", "data-stream-key": key, role: "region", "aria-label": "Recent log for " + (agent.label || agent.title || agent.role || agent.id) });
      const entries = mergedEntries(agent, sessionId, events, liveLog, cardThinkingOn(key)).slice(-LIVE_LOG_LIMIT);
      for (const item of entries) {
        if (item.event) list.append(eventLine(item.event, () => inspectEventById(item.event.id), key));
        else if (item.entry) list.append(logEntryLine(item.entry, key, false));
        else list.append(h("button", { type: "button", class: "sw-log-line mono",
          // Content-stable key: a positional index shifts whenever the live tail is sliced.
          "data-focus-key": "stream:" + key + ":stdout:" + String(item.line).slice(0, 64),
          onclick: () => openFullLog(agent, sessionId), text: "> " + item.line }));
      }
      if (!entries.length) list.append(h("div", { class: "sw-ev-empty caption", text: agent.kind === "swarm" || agent.kind === "script" ? "No output yet." : "No tool calls recorded in the last hour." }));
      const state = logState(agent, sessionId);
      const unavailable = thinkingUnavailableText(agent, state);
      if (unavailable) {
        list.append(h("div", { class: "sw-ev-empty caption", text: unavailable }));
      }
      const jump = h("button", { type: "button", class: "btn sm sw-jump-latest", hidden: true,
        "data-focus-key": "stream:" + key + ":jump",
        text: "Jump to latest", onclick: () => { list.scrollTop = list.scrollHeight; jump.hidden = true; } });
      list.addEventListener("scroll", () => {
        jump.hidden = list.scrollHeight - list.clientHeight - list.scrollTop < 32;
      });
      return h("div", { class: "sw-stream-wrap" }, list, jump);
    }

    function logKey(agent, bossSessionId) {
      return agentKey(agent, bossSessionId);
    }

    function logIdentity(agent, bossSessionId) {
      if (agent.kind === "swarm" || agent.kind === "script") {
        const key = agent.node_id;
        return key && key.includes("|") ? { session: key.slice(0, key.indexOf("|")), agent: key.slice(key.indexOf("|") + 1) } : null;
      }
      if (agent.kind === "subagent") return bossSessionId && (agent.agent_id || agent.id)
        ? { session: bossSessionId, agent: agent.agent_id || agent.id } : null;
      if (agent.session_id && agent.agent_id) return { session: agent.session_id, agent: agent.agent_id };
      return null;
    }

    function findLogAgent(key) {
      const resolved = resolveAgentKey(key);
      for (const p of (hierData && hierData.projects) || []) {
        for (const boss of p.bosses || []) {
          if (logKey(boss, boss.session_id) === key || logKey(boss, boss.session_id) === resolved) {
            return { agent: boss, sessionId: boss.session_id };
          }
          for (const child of boss.children || []) {
            if (logKey(child, boss.session_id) === key || logKey(child, boss.session_id) === resolved) {
              return { agent: child, sessionId: boss.session_id };
            }
          }
        }
        for (const child of p.orphans || []) {
          if (logKey(child, "") === key || logKey(child, "") === resolved) return { agent: child, sessionId: "" };
        }
      }
      return null;
    }

    function printable(value) {
      return typeof value === "string" ? value : value == null ? "" : JSON.stringify(value, null, 2);
    }

    function runnerEntry(raw, index) {
      const kind = raw.kind || "stdout";
      const parts = [raw.text ?? raw.line];
      if (kind.startsWith("tool")) {
        parts.unshift(raw.tool || raw.tool_name || raw.name);
        const duration = raw.duration_ms ?? raw.durationMs;
        if (duration != null) parts.push("Duration: " + duration + " ms");
        for (const [label, value] of [["Input", raw.tool_input ?? raw.input], ["Output", raw.tool_output ?? raw.output ?? raw.result]]) {
          if (value != null) parts.push(label + ": " + printable(value));
        }
      }
      return { kind, ts: Number(raw.ts) || 0, text: parts.filter((p) => p != null).map(printable).join("\n"),
        id: "runner:" + (raw.id ?? (String(raw.ts || 0) + ":" + index)) };
    }

    async function fetchTaskLog(log) {
      const agent = log.agent;
      if (!log.summary || !agent.pipeline_id || !agent.id || log.taskBusy || Date.now() - log.lastTaskRead < 2500) return;
      log.taskBusy = true;
      log.taskStatusAtRead = agent.status;
      log.lastTaskRead = Date.now();
      try {
        const res = await V2.api.get("/api/swarm/task_log", { pipeline_id: agent.pipeline_id, task_id: agent.id, limit: 800 }).catch(() => null);
        if (fullLog !== log || !res?.available) return;
        log.taskMeta = res.meta || {};
        log.taskEvents = [];
        log.runner = [];
        for (const [index, item] of (res.entries || []).entries()) {
          if (!item) continue;
          const event = item.event || (item.kind === "event" || item.event_type ? item : null);
          if (event?.id != null) log.taskEvents.push(event);
          else log.runner.push(runnerEntry(item, index));
        }
        log.raw = Array.isArray(res.raw_tail) ? res.raw_tail : (res.raw_tail ? res.raw_tail.split(/\r?\n/) : []);
        renderLogSummary(log);
        renderFullLog(log);
      } finally {
        log.taskBusy = false;
      }
    }

    function renderLogSummary(log) {
      if (!log.summary) return;
      const c = { ...log.agent, ...log.taskMeta };
      const summary = log.summary;
      const open = new Set(Array.from(summary.querySelectorAll("details")).filter((d) => d.open).map((d) => d.dataset.section));
      const section = (name, caption, body) => h("details", { "data-section": name, open: open.has(name) }, h("summary", { text: caption, "data-focus-key": "summary:" + name }), body);
      const elapsed = c.duration_ms ?? c.durationMs;
      const activeKey = summary.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
      summary.textContent = "";
      summary.append(h("div", { class: "sw-identity" }, h("strong", { text: "Worker routing" }), harnessBadge(c.launch_harness, "from "),
        cliBadge(c.cli, c.kind), chip(c.model), chip(c.effort), chip(c.backend), chip(c.status),
        elapsed != null ? chip("Elapsed: " + fmtMsShort(elapsed)) : null, c.pid ? chip("PID " + c.pid) : null));
      const routing = workerMeta(c);
      if (routing) summary.append(routing);
      if (c.worktree) summary.append(h("div", { class: "sw-identity" }, h("span", { class: "mono", text: c.worktree })));
      if (Array.isArray(c.attempts) && c.attempts.length) {
        const table = h("table", {}, h("thead", {}, h("tr", {}, ...["#", "CLI", "Model", "Pool", "Duration", "Exit", "Outcome", "Reason"].map((text) => h("th", { scope: "col", text })))));
        const body = h("tbody");
        c.attempts.forEach((a, i) => body.append(h("tr", {}, ...[i + 1, a.cli || a.provider, a.model, a.pool,
          fmtMsShort(a.durationMs ?? a.duration_ms), a.exitCode ?? a.exit_code, a.outcome, a.reason].map((value) => h("td", { text: value ?? "—" })))));
        table.append(body);
        summary.append(section("attempts", "Attempt & relay history (" + c.attempts.length + ")", h("div", { class: "sw-attempts" }, table)));
      }
      if (c.finalResult?.trim()) summary.append(section("result", "Final result", h("pre", { class: "sw-result mono", text: c.finalResult })));
      restoreFocus(summary, activeKey);
    }

    function logCategory({ event, entry, line }) {
      if (event) return /error|failure/i.test(event.event_type) ? "Errors" : "Tools";
      if (entry?.kind === "thinking") return "Thinking";
      if (entry?.kind === "text") return "Replies";
      if (entry?.kind === "stderr" || /^\[ERR\]/.test(entry?.text || line || "")) return "Errors";
      if (entry?.kind.startsWith("tool")) return "Tools";
      return "Other";
    }

    function fullLogEntries(log) {
      const found = findLogAgent(log.key);
      const events = new Map(log.taskEvents.map((event) => [event.id, event]));
      for (const event of log.events) events.set(event.id, event);
      const entries = mergedEntries(found?.agent || log.agent, found?.sessionId || log.sessionId,
        [...events.values()], log.runner.length ? [] : log.lines, log.showThinking);
      if (!log.runner.length) return entries;
      // A Pi transcript and the runner can report the same block. Only dedupe across sources.
      const signature = (e) => JSON.stringify([e.ts, e.kind, e.text]);
      const seen = new Set(entries.filter((item) => item.entry).map((item) => signature(item.entry)));
      for (const entry of log.runner) {
        if ((entry.kind !== "thinking" || log.showThinking) && !seen.has(signature(entry))) entries.push({ ts: entry.ts, entry });
      }
      return entries.sort((a, b) => a.ts - b.ts);
    }

    function renderFullLog(log) {
      const { list, meta, filter } = log;
      const term = filter.value.trim().toLowerCase();
      const activeKey = list.contains(document.activeElement) ? document.activeElement.dataset.focusKey : null;
      const nearBottom = list.scrollHeight - list.clientHeight - list.scrollTop < 32;
      const oldTop = list.scrollTop;
      list.textContent = "";
      const stream = fullLogEntries(log);
      const counts = { All: stream.length, "Raw .log": log.raw.length };
      for (const item of stream) { const group = logCategory(item); counts[group] = (counts[group] || 0) + 1; }
      for (const [name, button] of log.categories) {
        button.textContent = name + " (" + (counts[name] || 0) + ")";
        button.setAttribute("aria-pressed", String(name === log.category));
      }
      const raw = log.category === "Raw .log";
      const entries = raw ? log.raw.map((line) => ({ line })) : stream;
      const shown = entries.map((item, index) => ({ ...item, number: index + 1 })).filter((item) => {
        const { event, entry, line } = item;
        if (!raw && log.category !== "All" && logCategory(item) !== log.category) return false;
        if (!term) return true;
        return String(event ? fmtClock(event.ts, true) + " " + (event.tool_name || event.event_type) + " " + (event.tool_input || "")
          : entry ? fmtClock(entry.ts, true) + " " + entry.kind + " " + (entry.tool || "") + " " + entry.text : line)
          .toLowerCase().includes(term);
      });
      shown.forEach(({ event, entry, line, number }) => {
        const body = event ? h("button", { type: "button", class: "sw-full-line mono" + (event.is_loop ? " is-loop" : ""),
          text: fmtClock(event.ts, true) + "  " + (event.event_type === "PreToolUse" ? "▸" : "✓") + " " + (event.tool_name || event.event_type) + "  " + (event.tool_input || "") + (event.truncated ? " … [preview; click for full]" : ""),
          "data-focus-key": "full:" + log.key + ":tool:" + event.id,
          onclick: () => { log.drawer.close(); inspectEventById(event.id); } })
          : entry ? logEntryLine(entry, log.key, log)
            : h("span", { class: "sw-full-line mono", text: raw ? line : "> " + line });
        list.append(h("div", { class: "sw-full-row" },
          h("span", { class: "sw-full-number num", text: String(number) }), body));
      });
      const state = thinkingLogs.get(log.key);
      const foundForMsg = findLogAgent(log.key);
      const unavailableMsg = foundForMsg
        ? thinkingUnavailableText(foundForMsg.agent, state || logState(foundForMsg.agent, foundForMsg.sessionId))
        : null;
      if (!raw && unavailableMsg && !log.runner.some((e) => e.kind === "thinking")) list.append(
        h("p", { class: "sw-ev-empty caption", text: unavailableMsg }));
      if (!shown.length) list.append(h("p", { class: "secondary", text: term ? "No lines match this filter." : raw ? "No raw task log available." : log.category === "All" ? "No output yet." : "No " + log.category.toLowerCase() + " in this stream." }));
      meta.textContent = "Showing " + shown.length + " of " + entries.length + " lines. " + (raw ? "Raw runner log tail." : log.limitNote);
      list.scrollTop = term ? 0 : nearBottom ? list.scrollHeight : oldTop;
      if (activeKey) {
        const want = resolveFocusKey(activeKey);
        Array.from(list.querySelectorAll("[data-focus-key]"))
          .find((node) => node.dataset.focusKey === want || node.dataset.focusKey === activeKey)
          ?.focus({ preventScroll: true });
      }
    }

    function refreshFullLogFromHierarchy() {
      if (!fullLog) return;
      const found = findLogAgent(fullLog.key);
      if (!found) return;
      const { agent } = found;
      const canonical = logKey(agent, found.sessionId);
      if (fullLog.key !== canonical) {
        // The worker's key changed (worker:<pipeline>:<id> → node_id once the hook
        // event merged server-side); keep the open drawer bound to the same agent.
        if (thinkingLogs.has(fullLog.key) && !thinkingLogs.has(canonical)) {
          thinkingLogs.set(canonical, thinkingLogs.get(fullLog.key));
        }
        fullLog.key = canonical;
      }
      if (!fullLog.identity) fullLog.identity = logIdentity(agent, found.sessionId);
      if (fullLog.identity) {
        const present = new Set(fullLog.events.map((e) => e.id));
        for (const e of (agent.events || []).slice().reverse()) {
          if (!present.has(e.id)) { fullLog.events.push(e); present.add(e.id); }
        }
        fullLog.events.sort((a, b) => a.id - b.id);
      } else {
        const tail = agent.live_log || [];
        if (tail.length) {
          const overlap = Math.min(fullLog.lines.length, tail.length);
          let matched = 0;
          for (let n = overlap; n > 0; n--) {
            if (fullLog.lines.slice(-n).join("\u0000") === tail.slice(0, n).join("\u0000")) { matched = n; break; }
          }
          fullLog.lines.push(...tail.slice(matched));
          if (fullLog.lines.length > LIVE_LOG_LIMIT) fullLog.lines.splice(0, fullLog.lines.length - LIVE_LOG_LIMIT);
        }
      }
      fullLog.agent = agent;
      renderLogSummary(fullLog);
      const live = agent.running || isLiveStatus(agent.status);
      // Include the last write after a worker exits (result, exit code and final tail).
      if (live || fullLog.taskStatusAtRead !== agent.status) fetchTaskLog(fullLog);
      if (live) fetchThinkingLog(agent, found.sessionId);
      renderFullLog(fullLog);
    }

    function fullNameOf(item, fallback) {
      if (!item) return String(fallback || "");
      const id = item.id == null ? "" : String(item.id);
      const title = item.title == null ? "" : String(item.title);
      if (id && title && title !== id && !id.includes("|") && !title.startsWith(id + ":")) return id + ": " + title;
      return String(title || item.label || fallback || "");
    }

    function openFullLog(agent, bossSessionId) {
      const identity = logIdentity(agent, bossSessionId);
      const key = logKey(agent, bossSessionId);
      const label = agent.label || agent.title || agent.role || agent.id;
      const container = h("div", { class: "sw-full-log" });
      const filter = h("input", { type: "search", class: "sw-full-filter", placeholder: "Filter within log", "aria-label": "Filter within log" });
      const meta = h("p", { class: "caption sw-full-meta" });
      const list = h("div", { class: "sw-full-list", role: "region", "aria-label": "Full log lines" });
      const hasEvents = Boolean(identity);
      const log = {
        agent, sessionId: bossSessionId, category: "All", categories: new Map(), expandAll: false, exceptions: new Set(),
        runner: [], taskEvents: [], raw: [], lastTaskRead: 0, taskMeta: {},
        summary: ["swarm", "script"].includes(agent.kind) ? h("section", { class: "sw-log-summary", "aria-label": "Worker routing and results" }) : null,
        key, identity, filter, meta, list, showThinking: loadBool(DRAWER_THINKING_KEY, true),
        events: (agent.events || []).slice().reverse(), lines: (agent.live_log || []).slice(),
        limitNote: hasEvents ? "Loading hook history…" : "Showing recent worker output; older stdout lines may be unavailable.",
        drawer: null,
      };
      const wrapBtn = h("button", { type: "button", class: "btn ghost sm", "aria-pressed": "true", text: "Wrap: on",
        onclick: () => {
          const nowrap = list.classList.toggle("is-nowrap");
          wrapBtn.setAttribute("aria-pressed", String(!nowrap));
          wrapBtn.textContent = nowrap ? "Wrap: off" : "Wrap: on";
        } });
      const thinkBtn = h("button", { type: "button", class: "btn ghost sm", "aria-pressed": String(log.showThinking),
        text: "Thinking: " + (log.showThinking ? "on" : "off"),
        onclick: () => {
          log.showThinking = !log.showThinking;
          saveBool(DRAWER_THINKING_KEY, log.showThinking);
          thinkBtn.textContent = "Thinking: " + (log.showThinking ? "on" : "off");
          thinkBtn.setAttribute("aria-pressed", String(log.showThinking));
          renderFullLog(log);
        } });
      filter.addEventListener("input", () => renderFullLog(log));
      const categories = h("div", { class: "sw-log-categories", role: "group", "aria-label": "Log category" });
      for (const name of ["All", "Thinking", "Tools", "Replies", "Errors", ...(log.summary ? ["Raw .log"] : [])]) {
        const button = h("button", { type: "button", class: "btn ghost sm", onclick: () => { log.category = name; renderFullLog(log); } });
        categories.append(button);
        log.categories.set(name, button);
      }
      const expand = h("button", { type: "button", class: "btn ghost sm", text: "Expand all", onclick: () => {
        log.expandAll = !log.expandAll;
        log.exceptions.clear();
        expand.textContent = log.expandAll ? "Collapse all" : "Expand all";
        renderFullLog(log);
      } });
      if (log.summary) container.append(log.summary);
      container.append(categories, h("div", { class: "sw-log-tools" }, filter, thinkBtn, wrapBtn, expand,
        copyButton("Copy log previews", () => fullLogEntries(log).map(({ event, entry, line }) => event
          ? fmtClock(event.ts, true) + "  " + event.event_type + " " + (event.tool_name || "") + "  " + (event.tool_input || "")
          : entry ? fmtClock(entry.ts, true) + "  " + entry.kind + " " + entry.text : "> " + line).join("\n"))), meta, list);
      if (fullLog) fullLog.drawer.close();
      log.drawer = V2.ui.drawer({ title: "Full log · " + fullNameOf(agent, label), content: container,
        onClose: () => { if (fullLog === log) fullLog = null; } });
      document.querySelector(".v2-drawer")?.classList.add("sw-wide-drawer");
      fullLog = log;
      renderLogSummary(log);
      fetchTaskLog(log);
      renderFullLog(log);
      fetchThinkingLog(agent, bossSessionId);
      if (!identity) return;
      V2.api.get("/api/events", { limit: FULL_LOG_LIMIT }).then((data) => {
        if (fullLog !== log) return;
        const found = (data.events || []).filter((e) => e.session_id === identity.session && e.agent_id === identity.agent);
        const byId = new Map(found.map((e) => [e.id, e]));
        for (const e of log.events) if (!byId.has(e.id)) byId.set(e.id, e);
        log.events = Array.from(byId.values()).sort((a, b) => a.id - b.id);
        log.limitNote = "Hook history is limited to the newest " + FULL_LOG_LIMIT + " events across all agents (up to 7 days); older agent events may be missing. Filter/copy use previews; click a tool call for full input/output.";
        renderFullLog(log);
      }).catch((err) => {
        if (fullLog !== log) return;
        log.limitNote = "Could not load longer hook history: " + err.message + ". Showing recent hierarchy events only.";
        renderFullLog(log);
      });
    }

    function buildBossStreamCard(b) {
      const bShut = collapsedBosses.has(b.session_id);
      const highlighted = selectedKey();
      const kids = (b.children || []).filter((c) => showAllIdle || isLiveStatus(c.status) || c.running || agentKey(c, b.session_id) === highlighted);

      const headLeft = h("div", { class: "sw-card-head-left" },
        h("button", {
          type: "button",
          class: "sw-agent-link",
          title: b.title || b.label || b.agent_id,
          "data-full-name": b.title || b.label || b.agent_id,
          "data-focus-key": "card-name:" + b.session_id,
          onclick: () => setHighlightedAgent(b.session_id),
          text: b.label || b.agent_id,
        }),
        harnessBadge(b.harness),
        b.model ? h("span", { class: "sw-model-badge mono", text: b.model }) : null,
        h("span", { class: "caption num", text: (b.event_count || 0) + " events · " + V2.fmt.rel(b.last_seen) })
      );

      const headRight = h("div", { class: "sw-card-head-right" });
      if (kids.length) {
        headRight.append(
          h("button", {
            type: "button",
            class: "btn ghost sm",
            "data-focus-key": "card-collapse:" + b.session_id,
            onclick: () => toggleBossCollapse(b.session_id),
            text: (bShut ? "▸ Show " : "▾ Hide ") + kids.length + " child" + (kids.length === 1 ? "" : "ren"),
          })
        );
      }
      headRight.append(
        thinkingToggle(b, b.session_id),
        h("button", { type: "button", class: "btn ghost sm", "data-focus-key": "card-full:" + b.session_id, text: "View full log", onclick: () => openFullLog(b, b.session_id) }),
        V2.ui.status(mapV2State(b.status, b.running), b.running ? "running" : (b.status || "idle")),
        h("button", {
          type: "button",
          class: "btn ghost sm",
          title: "Mark boss session ended",
          "data-focus-key": "card-end:" + b.session_id,
          onclick: () => confirmEndAgent({ session_id: b.session_id, agent_id: b.agent_id, label: b.label || b.agent_id }),
          text: "End",
        })
      );

      const bossCard = h("div", { class: "sw-ev-card is-boss", id: "boss-" + b.session_id, "data-agent-key": b.session_id },
        h("div", { class: "sw-card-head" }, headLeft, headRight),
        buildWaterfallBar(b.id),
        buildEventStreamList(b.events, null, b, b.session_id)
      );

      const wrap = h("div", { class: "sw-boss-group" }, bossCard);
      if (!bShut && kids.length) {
        wrap.append(buildChildrenPipelines(kids, b.session_id));
      }
      return wrap;
    }

    function buildChildrenPipelines(kids, bossSessionId) {
      const container = h("div", { class: "sw-children-wrap" });
      const groups = [];
      for (const c of kids) {
        const k = c.pipeline_id || c.pipeline || "";
        let g = groups.find((x) => x.k === k);
        if (!g) {
          g = { k, name: c.pipeline, list: [] };
          groups.push(g);
        }
        g.name ||= c.pipeline;
        g.launch_harness ||= c.launch_harness;
        g.pipeline_mode ||= c.pipeline_mode;
        g.list.push(c);
      }

      for (const g of groups) {
        if (g.k) {
          container.append(
            h("div", { class: "sw-pipe-head" },
              h("strong", { text: g.name || "Pipeline", title: g.name || "Pipeline", "data-full-name": g.name || "Pipeline" }),
              harnessBadge(g.launch_harness, "from "), chip(g.pipeline_mode),
              h("span", { class: "caption mono", text: " · " + g.k + " · " + g.list.length + " worker" + (g.list.length === 1 ? "" : "s") })
            )
          );
        }
        const grid = h("div", { class: "sw-child-grid" });
        for (const c of g.list) {
          grid.append(buildChildStreamCard(c, bossSessionId));
        }
        container.append(grid);
      }
      return container;
    }

    function buildChildStreamCard(c, bossSessionId) {
      const live = isLiveStatus(c.status) || c.running;
      const cardId = c.kind === "subagent" ? "node-" + c.id : "node-w-" + (c.pipeline_id ? c.pipeline_id + "-" : "") + c.id;
      const wt = c.worktree || "";
      const key = agentKey(c, bossSessionId);
      const wtName = wt ? wt.split("/").pop() : "no worktree";

      const headLeft = h("div", { class: "sw-card-head-left" },
        h("span", { class: "sw-role-tag", "data-kind": c.kind, text: c.kind === "swarm" ? "swarm worker" : c.kind === "script" ? "script" : "subagent" }),
        h("button", {
          type: "button",
          class: "sw-agent-link",
          title: fullNameOf(c, c.label || c.id),
          "data-full-name": fullNameOf(c, c.label || c.id),
          "data-focus-key": "card-name:" + key,
          onclick: () => setHighlightedAgent(key),
          text: c.label || c.title || c.role || c.id,
        }),
        cliBadge(c.cli, c.kind),
        c.model ? h("span", { class: "sw-model-badge mono", text: c.model }) : null,
        c.effort ? h("span", { class: "sw-effort-badge mono", text: c.effort }) : null
      );

      const headRight = h("div", { class: "sw-card-head-right" });
      if (live && c.pid) {
        headRight.append(
          h("button", {
            type: "button",
            class: "btn danger sm",
            title: "SIGKILL PID " + c.pid + " and subprocesses",
            "data-focus-key": "card-kill:" + key,
            onclick: () => confirmKillWorker({
              workerId: c.id,
              label: c.label || c.title || c.id,
              pid: c.pid,
              pipeline_id: c.pipeline_id || null,
            }),
            text: "Kill worker",
          })
        );
      } else if (c.kind === "subagent" && bossSessionId && c.agent_id) {
        headRight.append(
          h("button", {
            type: "button",
            class: "btn ghost sm",
            "data-focus-key": "card-end:" + key,
            onclick: () => confirmEndAgent({ session_id: bossSessionId, agent_id: c.agent_id, label: c.label || c.role }),
            text: "End",
          })
        );
      }
      headRight.append(
        thinkingToggle(c, bossSessionId),
        h("button", { type: "button", class: "btn ghost sm", "data-focus-key": "card-full:" + key, text: "View full log", onclick: () => openFullLog(c, bossSessionId) }),
        V2.ui.status(mapV2State(c.status, c.running), c.status || "idle"),
        h("span", { class: "caption num", text: c.duration_ms ? fmtMsShort(c.duration_ms) : V2.fmt.rel(c.last_seen) })
      );

      const card = h("div", { class: "sw-ev-card is-child", id: cardId, "data-agent-key": key },
        h("div", { class: "sw-card-head" }, headLeft, headRight),
        c.kind !== "subagent" ? workerMeta(c) : null,
        c.node_id || c.kind === "subagent" ? buildWaterfallBar(c.node_id || c.id) : null,
        buildEventStreamList(c.events, c.live_log, c, bossSessionId)
      );

      if (c.kind !== "subagent") {
        card.append(
          h("div", { class: "sw-card-foot" },
            h("span", { class: "caption mono", text: (c.pipeline || "") + (c.attached_by === "project" ? " · attached by project" : "") + " · " + wtName + (wt && !c.worktree_exists ? " (removed)" : "") })
          )
        );
      }
      return card;
    }

    function legendItem(kind, text) {
      return h("span", { class: "sw-legend-item" },
        h("span", { class: "sw-legend-swatch", "data-kind": kind, "aria-hidden": "true" }),
        h("span", { text })
      );
    }

    // Responsive redraw + postMessage support for cross-frame santa:focus
    const onResize = () => {
      if (tlData) drawTimeline();
    };
    const onMessage = (ev) => {
      if (ev.origin !== location.origin) return;
      const d = ev.data;
      if (d && d.type === "santa:focus" && d.session_id) {
        setHighlightedAgent(d.session_id);
      }
    };
    const onEscape = (ev) => {
      if (ev.key === "Escape" && selectedKey() && !document.querySelector(".v2-drawer")) {
        ev.preventDefault();
        setHighlightedAgent(null);
      }
    };
    window.addEventListener("resize", onResize);
    window.addEventListener("message", onMessage);
    document.addEventListener("keydown", onEscape);

    unmountCleanup = () => {
      mounted = false;
      if (fullLog) fullLog.drawer.close();
      window.removeEventListener("resize", onResize);
      window.removeEventListener("message", onMessage);
      document.removeEventListener("keydown", onEscape);
      skTl.cancel();
      skPerf.cancel();
      skLive.cancel();
    };

    // Start polling via ctx.poll (every 2.5s while visible, exponential backoff on failure)
    ctx.poll(() => refreshAll(false), 2500);
  },

  unmount() {
    if (unmountCleanup) {
      unmountCleanup();
      unmountCleanup = null;
    }
  },
});

})();

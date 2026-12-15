"use strict";
// Run production app.js and swarm.js in a small DOM shim; no UI logic is copied here.
const fs = require("node:fs");
const vm = require("node:vm");
const out = { errors: [], checks: {} };
const listeners = new Map();
const ids = new Map();
let active = null;
const roots = [];

function textNode(value) { return { nodeType: 3, textContent: String(value), parentElement: null }; }
function children(node) { return (node.children || []).flatMap((child) => [child, ...children(child)]); }
function classes(node) { return String(node.className || "").split(/\s+/).filter(Boolean); }
function matches(node, selector) {
  if (selector.includes(",")) return selector.split(",").some((part) => matches(node, part.trim()));
  if (selector === "[hidden]") return node.hidden;
  if (selector === "[data-focus-key]") return !!node.dataset.focusKey;
  if (selector === "[data-agent-focus]") return !!node.dataset.agentFocus;
  if (selector === "[data-stream-key]") return !!node.dataset.streamKey;
  if (selector === "[data-key]") return !!node.dataset.key;
  if (selector === "[data-event-id]") return !!node.dataset.eventId;
  if (selector === "[data-span-idx]") return !!node.dataset.spanIdx;
  if (selector === "[data-boss-toggle]") return !!node.dataset.bossToggle;
  if (selector === "tbody tr[data-key]") return node.tagName === "TR" && !!node.dataset.key;
  if (selector === "input[type=checkbox]") return node.tagName === "INPUT" && node.getAttribute("type") === "checkbox";
  if (selector === ".v2-tablebar button") return node.tagName === "BUTTON" && node.parentElement?.className === "v2-tablebar";
  const attr = selector.match(/^\[([a-z-]+)(?:\^?="([^"]*)")?\]$/);
  if (attr) {
    const value = node.getAttribute(attr[1]);
    return value !== null && (attr[2] === undefined || (selector.includes("^=") ? value.startsWith(attr[2]) : value === attr[2]));
  }
  const tagClass = selector.match(/^([a-z]+)?(\.[a-z0-9-]+)?(\[[^\]]+\])?$/i);
  if (tagClass) return (!tagClass[1] || node.tagName === tagClass[1].toUpperCase())
    && (!tagClass[2] || classes(node).includes(tagClass[2].slice(1)))
    && (!tagClass[3] || matches(node, tagClass[3]));
  return false;
}
function makeEl(tag) {
  const node = {
    nodeType: 1, tagName: tag.toUpperCase(), children: [], attrs: {}, dataset: {}, style: {},
    className: "", id: "", hidden: false, parentElement: null, scrollTop: 0, scrollHeight: 400,
    clientHeight: 216, clientWidth: 860, offsetWidth: 200, offsetHeight: 30, value: "",
    append(...items) { for (const item of items) this.appendChild(item?.nodeType ? item : textNode(item)); },
    appendChild(item) { if (!item) return; item.parentElement = this; this.children.push(item); return item; },
    replaceWith(other) { const parent = this.parentElement; if (!parent) return; const index = parent.children.indexOf(this); parent.children[index] = other; other.parentElement = parent; this.parentElement = null; },
    remove() { if (!this.parentElement) return; const items = this.parentElement.children; items.splice(items.indexOf(this), 1); this.parentElement = null; },
    setAttribute(key, val) { this.attrs[key] = String(val); if (key === "id") this.id = String(val); if (key === "class") this.className = String(val);
      if (key === "hidden") this.hidden = true; if (key.startsWith("data-")) this.dataset[key.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(val); },
    getAttribute(key) { return this.attrs[key] ?? null; },
    removeAttribute(key) { delete this.attrs[key]; if (key === "hidden") this.hidden = false; },
    hasAttribute(key) { return key in this.attrs; },
    addEventListener(type, fn) { const set = listeners.get(this) || new Map(); const arr = set.get(type) || []; arr.push(fn); set.set(type, arr); listeners.set(this, set); },
    removeEventListener(type, fn) { const set = listeners.get(this); if (set) set.set(type, (set.get(type) || []).filter((item) => item !== fn)); },
    dispatchEvent(event) { for (const fn of listeners.get(this)?.get(event.type) || []) fn({ target: this, currentTarget: this, preventDefault() {}, stopPropagation() {}, ...event }); },
    click() { this.dispatchEvent({ type: "click" }); },
    focus() { active = this; }, blur() { if (active === this) active = null; },
    querySelector(selector) { return children(this).find((child) => child.nodeType === 1 && matches(child, selector)) || null; },
    querySelectorAll(selector) { return children(this).filter((child) => child.nodeType === 1 && matches(child, selector)); },
    closest(selector) { let cursor = this; while (cursor) { if (matches(cursor, selector)) return cursor; cursor = cursor.parentElement; } return null; },
    contains(other) { return other === this || children(this).includes(other); },
    getBoundingClientRect() { return this._rect || { top: 0, bottom: 300, left: 0, right: 860, width: 860, height: 300 }; },
    scrollIntoView() { this.scrolled = true; },
    get textContent() { return this._text ?? this.children.map((child) => child.textContent).join(""); },
    set textContent(value) { this._text = String(value); this.children = []; },
    get innerHTML() { return this._html ?? this.textContent; },
    set innerHTML(value) { this._html = String(value); this._text = ""; this.children = []; },
  };
  node.classList = {
    add: (...items) => { node.className = [...new Set([...classes(node), ...items])].join(" "); },
    remove: (...items) => { node.className = classes(node).filter((c) => !items.includes(c)).join(" "); },
    contains: (item) => classes(node).includes(item),
    toggle: (item, force) => { const enabled = force ?? !classes(node).includes(item); if (enabled) node.classList.add(item); else node.classList.remove(item); return enabled; },
  };
  roots.push(node);
  return node;
}
const document = {
  readyState: "loading", hidden: false, documentElement: makeEl("html"), body: makeEl("body"),
  createElement: makeEl, createElementNS: (_, tag) => makeEl(tag), createTextNode: textNode,
  createDocumentFragment: () => makeEl("fragment"), getElementById: (id) => ids.get(id) || null,
  querySelector: (selector) => [document.body, ...children(document.body), ...children(ids.get("overlays") || {})]
    .find((node) => node.nodeType === 1 && matches(node, selector)) || null,
  querySelectorAll: (selector) => [document.body, ...children(document.body), ...children(ids.get("overlays") || {})]
    .filter((node) => node.nodeType === 1 && matches(node, selector)),
  addEventListener(type, fn) { const entries = listeners.get(this) || new Map(); entries.set(type, [...(entries.get(type) || []), fn]); listeners.set(this, entries); },
  removeEventListener(type, fn) { const entries = listeners.get(this); entries?.set(type, (entries.get(type) || []).filter((item) => item !== fn)); },
};
Object.defineProperty(document, "activeElement", { get: () => active });
const storage = new Map();
const localStorage = { getItem: (k) => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, String(v)) };
const location = { hash: "#/swarm?range=1800", origin: "http://localhost" };
const history = { pushState(_s, _t, hash) { location.hash = hash; }, replaceState(_s, _t, hash) { location.hash = hash; } };
const scrollState = { y: 0, calls: [] };
const window = { document, location, history, localStorage, innerHeight: 900, innerWidth: 1280,
  get scrollY() { return scrollState.y; },
  get pageYOffset() { return scrollState.y; },
  scrollTo(x, y) {
    const top = typeof x === "object" ? (x && x.top) || 0 : y;
    scrollState.y = Number(top) || 0;
    scrollState.calls.push(scrollState.y);
  },
  addEventListener: document.addEventListener, removeEventListener: document.removeEventListener };
const matchMedia = () => ({ matches: true });
const CSS = { escape: (s) => String(s) };
const navigator = { clipboard: { writeText: async () => {} } };
Object.assign(globalThis, { document, window, location, history, localStorage, matchMedia, CSS });
Object.defineProperty(globalThis, "navigator", { value: navigator, configurable: true });
for (const id of ["page", "page-actions", "page-title", "page-purpose", "page-search", "nav", "live", "freshness", "swarm-chip", "source-chip", "loop-alert-slot", "toasts", "overlays", "theme-btn", "menu-btn", "sidebar"]) {
  const element = makeEl("div"); element.id = id; ids.set(id, element);
}
const boss = { harness: "agy", id: "session-boss|boss", session_id: "session-boss", agent_id: "boss", label: "Boss", status: "active", running: true,
  events: [{ id: 10, ts: 100, event_type: "PreToolUse", tool_name: "Read", tool_input: "file" }], children: [{
    kind: "swarm", id: "worker-a", node_id: "session-boss|worker-a", launch_session: "session-boss", worktree: "/tmp/task_worker-a",
    cli: "pi", model: "a/gpt-6.2-astra[1m]", effort: "medium", pinned_job: "santaclaude-plugin", jev_meta: { jev_p: 0.87 },
    pipeline_id: "pip", pipeline: "Build dashboard", launch_harness: "agy", pipeline_mode: "pinned",
    label: "Worker A", status: "running", running: true, events: [{ id: 11, ts: 101, event_type: "PreToolUse", tool_name: "Bash", tool_input: "pwd" }],
  }] };
const requests = [];
const api = {
  "/api/hierarchy": { projects: [{ name: "Project", bosses: [boss], orphans: [] }] },
  "/api/profiler": { agents: [] }, "/api/status": { pools: [] },
  "/api/timeline": { agents: [{ key: "session-boss|boss", is_boss: true, session_id: "session-boss", project: "Project", label: "Boss" },
    { key: "session-boss|worker-a", is_boss: false, session_id: "session-boss", project: "Project", label: "Worker A" }], spans: [] },
  "/api/project_status": {},
  "/api/swarm/task_log": { available: true, meta: { backend: "9router", finalResult: "Build passed",
    attempts: [{ cli: "pi", model: "astra", pool: "pinned", durationMs: 3000, exitCode: 0, outcome: "success", reason: "retried" }] },
    entries: [{ ts: 103, kind: "thinking", text: "Runner reasoning" }, { ts: 104, kind: "stderr", text: "[ERR] retrying" },
      { ts: 105, kind: "tool_use", tool: "Read", input: { path: "src" }, output: "runner payload", duration_ms: 200 }],
    raw_tail: ["Runner banner", "[ERR] retrying"] },
  "/v2api/agent_log": { available: true, source: "fixture", next_since: 102,
    entries: [{ ts: 101.1, kind: "thinking", text: "Reason about next step" }, { ts: 101.2, kind: "text", text: "Result ready" }] },
};
globalThis.fetch = async (url) => { const parsed = new URL(url, location.origin); requests.push(parsed);
  return { ok: true, status: 200, text: async () => JSON.stringify(api[parsed.pathname] || {}) }; };
try {
  vm.runInThisContext(fs.readFileSync(process.env.APPJS_PATH, "utf8"), { filename: process.env.APPJS_PATH });
  Object.defineProperty(globalThis, "V2", { value: window.V2 });
  vm.runInThisContext(fs.readFileSync(process.env.SWARMJS_PATH, "utf8"), { filename: process.env.SWARMJS_PATH });
} catch (error) { out.errors.push("load: " + error.stack); }
const spec = window.V2.tab("swarm");
const root = ids.get("page");
const params = { range: "1800" };
const ctx = { params, actions: ids.get("page-actions"), setFreshness() {}, announce() {}, toast() {},
  setParams(patch) { for (const [k, v] of Object.entries(patch)) { if (v == null) delete params[k]; else params[k] = String(v); } },
  poll(fn) { this.tick = fn; fn(); }, confirm: async () => false };
async function run() {
  spec.mount(root, ctx);
  await new Promise((resolve) => setTimeout(resolve, 30));
  const cards = () => root.querySelectorAll(".sw-ev-card");
  out.checks.initial_cards = cards().length;
  const selectedName = root.querySelectorAll(".sw-ev-card .sw-agent-link").find((node) => node.textContent === "Worker A")
    || root.querySelectorAll(".sw-agent-link").find((node) => node.textContent === "Worker A");
  selectedName?.click();
  out.checks.linked_cards = cards().length;
  out.checks.selected_card = cards().find((card) => card.getAttribute("aria-current") === "true")?.dataset.agentKey;
  out.checks.selected_row = root.querySelectorAll("tr[data-key]").find((row) => row.getAttribute("aria-current") === "true")?.dataset.key;
  out.checks.highlighted_lane = root.querySelector(".sw-timeline-svg")?.innerHTML.includes("is-highlighted") || false;
  out.checks.thinking_line = root.querySelectorAll(".sw-ev-stream").some((stream) => stream.textContent.includes("thinkingReason about next step"));
  out.checks.reply_line = root.querySelectorAll(".sw-ev-stream").some((stream) => stream.textContent.includes("replyResult ready"));
  const logReq = requests.filter((req) => req.pathname === "/v2api/agent_log");
  out.checks.thinking_params = logReq.some((req) => req.searchParams.get("session_id") === "session-boss"
    && req.searchParams.get("worktree") === "/tmp/task_worker-a");
  ctx.tick();
  await new Promise((resolve) => setTimeout(resolve, 20));
  out.checks.throttle = requests.filter((req) => req.pathname === "/v2api/agent_log").length === logReq.length;
  const workerKey = "session-boss|worker-a";
  const workerCard = cards().find((card) => card.dataset.agentKey === workerKey);
  out.checks.boss_harness = !!cards().find((card) => card.dataset.agentKey === "session-boss")?.querySelector('.sw-harness-badge[data-harness="agy"]');
  out.checks.pi_identity = workerCard?.querySelector('.sw-cli-badge[data-cli="pi"]')?.textContent === "CLI: pi"
    && workerCard.querySelector('.sw-model-badge')?.textContent === "a/gpt-6.2-astra[1m]"
    && workerCard.querySelector('.sw-effort-badge')?.textContent === "medium"
    && workerCard.querySelector('.sw-worker-meta')?.textContent.includes("pinned · santaclaude-plugin")
    && workerCard.querySelector('.sw-worker-meta')?.textContent.includes("87%");
  out.checks.pipeline_origin = root.querySelector('.sw-pipe-head')?.textContent.includes("from Antigravity")
    && root.querySelector('.sw-pipe-head')?.textContent.includes("pinned");
  out.checks.pi_poll = logReq.some((req) => req.searchParams.get("pipeline_id") === "pip" && req.searchParams.get("task_id") === "worker-a")
    && workerCard?.querySelector(".sw-ev-stream")?.textContent.includes("thinkingReason about next step")
    && logReq.some((req) => !req.searchParams.has("worktree") && !req.searchParams.has("pipeline_id"));
  const workerThinking = workerCard?.querySelectorAll("button").find((node) => node.textContent === "Thinking: on");
  workerThinking?.click();
  out.checks.per_card_toggle = !cards().find((card) => card.dataset.agentKey === workerKey)?.querySelector(".is-thinking")
    && !!cards().find((card) => card.dataset.agentKey === "session-boss")?.querySelector(".is-thinking")
    && localStorage.getItem("santa.v2.swarm.thinkingOn." + workerKey) === "0";
  workerThinking?.click();
  const state = root.querySelectorAll(".sw-ev-card").find((card) => card.dataset.agentKey === workerKey);
  const viewFull = state?.querySelectorAll("button").find((node) => node.textContent === "View full log");
  viewFull?.click();
  const fullLines = ids.get("overlays").querySelectorAll(".sw-full-line").map((line) => line.textContent);
  out.checks.drawer_entries = fullLines.some((line) => line.includes("Reason about next step"))
    && fullLines.some((line) => line.includes("Result ready"));
  out.checks.drawer_filter = !!ids.get("overlays").querySelector(".sw-full-filter");
  const drawerToggle = ids.get("overlays").querySelectorAll("button").find((node) => node.textContent === "Thinking: on");
  out.checks.drawer_toggle = Boolean(drawerToggle);
  await new Promise((resolve) => setTimeout(resolve, 20));
  const overlay = ids.get("overlays");
  const panel = overlay.querySelector(".sw-log-summary");
  const summaryText = panel?.children.map((el) => el.textContent).join(" ") || "";
  out.checks.runner_summary = ["9router", "retried", "Build passed"].every((s) => summaryText.includes(s));
  // The Diff tab is gone. This worker has a worktree, for which the perf table used to offer a "Diff"
  // row action, the worker card an "Inspect diff" button and this drawer an "Inspect diff" link:
  // none of them may be rendered any more.
  const diffControls = (host) => host.querySelectorAll("a, button").filter((node) => /^diff$|inspect diff/i.test(node.textContent)
    || /#\/diff/.test((node.getAttribute("href") || "") + (node.getAttribute("aria-label") || "")));
  out.checks.no_diff_controls = !diffControls(root).length && !diffControls(overlay).length
    && !/#\/diff|inspect diff/i.test(root.textContent + overlay.textContent);
  const taskReq = requests.filter((req) => req.pathname === "/api/swarm/task_log");
  out.checks.runner_request = taskReq.length === 1 && taskReq[0].searchParams.get("limit") === "800"
    && taskReq[0].searchParams.get("pipeline_id") === "pip" && taskReq[0].searchParams.get("task_id") === "worker-a";
  const lines = () => overlay.querySelectorAll(".sw-full-line");
  const hasLine = (str) => lines().some((line) => line.textContent.includes(str));
  out.checks.runner_stream = ["Runner reasoning", "[ERR] retrying", "runner payload", "200 ms"].every(hasLine)
    && !!overlay.querySelector('[data-focus-key="full:session-boss|worker-a:tool:11"]');
  const drawerBtn = (prefix) => overlay.querySelectorAll("button").find((btn) => btn.textContent.startsWith(prefix));
  drawerBtn("Expand all")?.click();
  out.checks.expand_runner = !!drawerBtn("Collapse all") && lines().filter((el) => el.textContent.includes("runner payload") || el.textContent.includes("Runner reasoning"))
    .every((el) => el.getAttribute("aria-expanded") === "true");
  drawerBtn("Errors (1)")?.click();
  out.checks.runner_filter = lines().length === 1 && hasLine("[ERR] retrying");
  drawerBtn("Raw .log (2)")?.click();
  out.checks.runner_raw = lines().length === 2 && hasLine("Runner banner") && overlay.querySelectorAll(".sw-full-number").map((el) => el.textContent).join() === "1,2";
  const taskReads = () => requests.filter((req) => req.pathname === "/api/swarm/task_log").length;
  const realNow = Date.now;
  try {
    await ctx.tick();
    out.checks.runner_throttle = taskReads() === 1;
    Date.now = () => realNow() + 3000;
    api["/api/swarm/task_log"].raw_tail.push("Late runner output");
    await ctx.tick();
    await new Promise((resolve) => setTimeout(resolve, 20));
    out.checks.runner_refresh = taskReads() === 2 && hasLine("Late runner output") && !!drawerBtn("Raw .log (3)");
  } finally { Date.now = realNow; }
  const closeDrawer = ids.get("overlays").querySelectorAll("button").find((node) => node.getAttribute("aria-label")?.startsWith("Close Full log"));
  closeDrawer?.click();
  const toggle = root.querySelectorAll(".sw-ev-card .sw-agent-link").find((node) => node.textContent === "Worker A")
    || cards().find((card) => card.dataset.agentKey === "session-boss|worker-a")?.querySelector(".sw-agent-link");
  toggle?.focus();
  ctx.tick();
  await new Promise((resolve) => setTimeout(resolve, 20));
  out.checks.focus_restored = document.activeElement?.dataset.focusKey === "card-name:session-boss|worker-a";
  document.addEventListener; // keyboard event below exercises the real Escape listener.
  for (const fn of listeners.get(document)?.get("keydown") || []) fn({ key: "Escape", preventDefault() {}, stopPropagation() {} });
  out.checks.cleared_on_escape = !root.querySelectorAll(".is-highlighted").length && !ctx.params.agent;
  out.checks.no_topology_or_focus_bar = !root.querySelector(".sw-panel-topo") && !root.querySelector(".sw-focus-bar");

  // ── Phase A: performance table keeps the server order until the user sorts ──
  const workerB = { kind: "swarm", id: "w", node_id: "session-b|w", agent_id: "w", launch_session: "session-b",
    label: "Worker B", status: "running", running: true, events: [] };
  const workerA = { kind: "swarm", id: "w", node_id: "session-a|w", agent_id: "w", launch_session: "session-a",
    label: "Worker A2", status: "running", running: true, events: [] };
  const bossB = { id: "session-b|boss", session_id: "session-b", agent_id: "boss", label: "Boss B",
    status: "active", running: true, first_seen: 10, last_seen: 20, events: [], children: [workerB] };
  const bossA = { id: "session-a|boss", session_id: "session-a", agent_id: "boss", label: "Boss A",
    status: "active", running: true, first_seen: 100, last_seen: 300, events: [], children: [workerA] };
  // Server order: Boss B (small elapsed) first; default elapsed-desc would flip them.
  api["/api/hierarchy"] = { projects: [{ name: "Project", bosses: [bossB, bossA], orphans: [] }] };
  await ctx.tick();
  await new Promise((resolve) => setTimeout(resolve, 20));
  const tableOrder = () => root.querySelectorAll("tbody tr[data-key]").map((row) => row.dataset.key);
  // Boss rows are keyed by session_id; children by node_id.
  const serverOrder = ["session-b", "session-b|w", "session-a", "session-a|w"];
  out.checks.default_order_server = JSON.stringify(tableOrder()) === JSON.stringify(serverOrder);
  out.checks.default_order_actual = tableOrder();
  const sortBtns = root.querySelectorAll(".th-sort");
  out.checks.default_sort_none = sortBtns.length > 0 && sortBtns.every((btn) => {
    const th = btn.parentElement;
    return th.getAttribute("aria-sort") === "none" && !(btn.querySelector(".chev")?.textContent || "").trim();
  });
  sortBtns[0]?.click(); // user clicks the Agent/Project header → sort applies
  out.checks.click_sort_applies = ctx.params.sort === "label:asc"
    && tableOrder()[0] === "session-a"
    && root.querySelectorAll(".th-sort")[0]?.parentElement.getAttribute("aria-sort") === "ascending";

  // ── Phase B: a hierarchy refresh keeps the reader's place and the highlight ──
  const plainWorker = { kind: "swarm", id: "worker-a", pipeline_id: "pip", launch_session: "session-boss",
    label: "Worker A", status: "running", running: true, model: "claude-opus",
    worktree: "/tmp/task_worker-a",
    events: [{ id: 11, ts: 101, event_type: "PreToolUse", tool_name: "Bash", tool_input: "pwd" }] };
  const plainBoss = { id: "session-boss|boss", session_id: "session-boss", agent_id: "boss", label: "Boss",
    status: "active", running: true, first_seen: 1, last_seen: 50,
    events: [{ id: 10, ts: 100, event_type: "PreToolUse", tool_name: "Read", tool_input: "file" }],
    children: [plainWorker] };
  api["/api/hierarchy"] = { projects: [{ name: "Project", bosses: [plainBoss], orphans: [] }] };
  await ctx.tick();
  await new Promise((resolve) => setTimeout(resolve, 20));
  const bCards = () => root.querySelectorAll(".sw-ev-card");
  const workerCardBefore = bCards().find((card) => card.dataset.agentKey === "worker:pip:worker-a");
  out.checks.worker_key_before_merge = Boolean(workerCardBefore);
  workerCardBefore?.querySelectorAll(".sw-agent-link").find((node) => node.textContent === "Worker A")?.click();
  // The highlight click re-renders the cards — re-query before positioning/focus.
  // User is mid-page reading the worker card; the boss card sits above the viewport.
  const liveWorkerCard = bCards().find((card) => card.dataset.agentKey === "worker:pip:worker-a");
  const liveBossCard = bCards().find((card) => card.dataset.agentKey === "session-boss");
  if (liveBossCard) liveBossCard._rect = { top: -800, bottom: -200, left: 0, right: 860, width: 860, height: 600 };
  if (liveWorkerCard) liveWorkerCard._rect = { top: 420, bottom: 720, left: 0, right: 860, width: 860, height: 300 };
  scrollState.y = 1200;
  scrollState.calls.length = 0;
  // Open the full-log drawer for the worker, then put keyboard focus on its Thinking toggle.
  liveWorkerCard?.querySelectorAll("button").find((node) => node.textContent === "View full log")?.click();
  liveWorkerCard?.querySelectorAll("button").find((node) => node.textContent === "Thinking: on")?.focus();
  for (const card of bCards()) card.scrolled = false;
  // Hook event merges server-side: the worker gains node_id; boss and worker gain new events.
  plainWorker.node_id = "session-boss|worker-a";
  plainWorker.events.push({ id: 50, ts: 105, event_type: "PreToolUse", tool_name: "Bash", tool_input: "new-worker-tool-event" });
  plainBoss.events.push({ id: 99, ts: 104, event_type: "PreToolUse", tool_name: "Read", tool_input: "boss-new-event" });
  await ctx.tick();
  await new Promise((resolve) => setTimeout(resolve, 20));
  out.checks.scroll_restored = scrollState.calls.length > 0;
  out.checks.highlight_survives_key_change = bCards().some((card) => card.dataset.agentKey === "session-boss|worker-a"
    && card.getAttribute("aria-current") === "true");
  const drawerLinesAfter = ids.get("overlays").querySelectorAll(".sw-full-line").map((line) => line.textContent);
  out.checks.drawer_follows_key_change = drawerLinesAfter.some((text) => text.includes("new-worker-tool-event"));
  out.checks.focus_survives_key_change = document.activeElement?.dataset.focusKey === "card-thinking:session-boss|worker-a";
  out.checks.no_scroll_into_view_on_refresh = bCards().every((card) => !card.scrolled);

  // ── Phase C: agy/muse workers never write a Claude transcript ──
  const closeDrawerBtn = ids.get("overlays").querySelectorAll("button")
    .find((node) => node.getAttribute("aria-label")?.startsWith("Close Full log"));
  closeDrawerBtn?.click();
  api["/v2api/agent_log"] = { available: false, reason: "Claude CLI transcript not found" };
  const providerWorker = (id, model, wt) => ({ kind: "swarm", id, node_id: "session-boss|" + id, agent_id: id,
    launch_session: "session-boss", label: id, status: "running", running: true, model, worktree: wt,
    events: [{ id: 20, ts: 110, event_type: "PreToolUse", tool_name: "Bash", tool_input: id + "-tool" }] });
  const bossC = { id: "session-boss|boss", session_id: "session-boss", agent_id: "boss", label: "Boss",
    status: "active", running: true, first_seen: 1, last_seen: 50, events: [],
    children: [
      providerWorker("w-agy", "agy/glm-5", "/tmp/agy-w"),
      providerWorker("w-muse", "muse/opus", "/tmp/muse-w"),
      providerWorker("w-claude", "claude-opus-5", "/tmp/claude-w"),
    ] };
  api["/api/hierarchy"] = { projects: [{ name: "Project", bosses: [bossC], orphans: [] }] };
  requests.length = 0;
  await ctx.tick();
  await new Promise((resolve) => setTimeout(resolve, 40));
  const logWorktrees = requests.filter((req) => req.pathname === "/v2api/agent_log")
    .map((req) => req.searchParams.get("worktree"));
  out.checks.agy_no_poll = !logWorktrees.includes("/tmp/agy-w");
  out.checks.muse_no_poll = !logWorktrees.includes("/tmp/muse-w");
  out.checks.claude_still_polls = logWorktrees.includes("/tmp/claude-w");
  const cardStreamText = (label) => {
    const card = root.querySelectorAll(".sw-ev-card")
      .find((node) => node.querySelectorAll(".sw-agent-link").some((link) => link.textContent === label));
    return card?.querySelector(".sw-ev-stream")?.textContent || "";
  };
  out.checks.agy_message = cardStreamText("w-agy")
    .includes("Thinking is not available for agy workers (no Claude transcript)");
  out.checks.muse_message = cardStreamText("w-muse")
    .includes("Thinking is not available for muse workers (no Claude transcript)");
  out.checks.claude_message = cardStreamText("w-claude")
    .includes("No thinking log for this worker (Claude CLI transcript not found)");
  // ── Phase D: list previews do not prefetch; clicking loads the complete event ──
  const FULL = 50000, preview = "I".repeat(1000);
  api["/api/events"] = { events: [{ id: 77, session_id: "session-boss", agent_id: "w-claude", ts: 120,
    event_type: "PreToolUse", tool_name: "Bash", tool_input: preview, tool_output: "O".repeat(1000),
    tool_input_len: FULL, tool_output_len: FULL, truncated: true }] };
  api["/api/event"] = { id: 77, session_id: "session-boss", agent_id: "w-claude", ts: 120, event_type: "PreToolUse",
    tool_name: "Bash", tool_input: "I".repeat(FULL), tool_output: "O".repeat(FULL) };
  requests.length = 0;
  root.querySelectorAll(".sw-ev-card").find((node) => node.dataset.agentKey === "session-boss|w-claude")
    ?.querySelectorAll("button").find((node) => node.textContent === "View full log")?.click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  const fullLine = () => ids.get("overlays").querySelectorAll(".sw-full-line").find((node) => node.dataset.focusKey?.endsWith(":tool:77"));
  out.checks.preview_listed = !!fullLine() && fullLine().textContent.includes(preview)
    && fullLine().textContent.includes("[preview; click for full]");
  out.checks.no_prefetch = requests.some((req) => req.pathname === "/api/events") && !requests.some((req) => req.pathname === "/api/event");
  fullLine()?.click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  out.checks.detail_fetch = requests.filter((req) => req.pathname === "/api/event").map((req) => req.searchParams.get("id")).join() === "77";
  const pres = ids.get("overlays").querySelectorAll(".sw-code-pre").map((node) => node.textContent);
  out.checks.detail_full_payload = pres.length === 2 && pres[0] === "I".repeat(FULL) && pres[1] === "O".repeat(FULL);
  // ── Phase E: v3 disclosure — live cards sit outside the analytical panels, which start closed ──
  const disclosure = () => {
    const button = root.querySelector(".sw-analytics-toggle");
    return [root.classList.contains("analytics-open"), button?.getAttribute("aria-expanded"), button?.textContent].join("|");
  };
  const closed = "false|false|Trace & Profiler ▸", opened = "true|true|Hide Trace & Profiler ▾";
  const flip = () => root.querySelector(".sw-analytics-toggle")?.click();
  out.checks.cards_outside_analytics = cards().length > 0
    && cards().every((card) => card.closest(".sw-live-section") && !card.closest(".sw-analytics-section"));
  const start = disclosure(), cardCount = cards().length;
  flip();
  const whileOpen = [disclosure(), cards().length];
  flip();
  out.checks.analytics_disclosure = start === closed && whileOpen.join("|") === opened + "|" + cardCount
    && disclosure() === closed && cards().length === cardCount && localStorage.getItem("santa.v3.swarm.analyticsOpen") === "0";
  // The shell resets #page's classes before every mount; a persisted "open" must still come back.
  flip();
  spec.unmount();
  root.textContent = ""; root.className = "page";
  spec.mount(root, ctx);
  await new Promise((resolve) => setTimeout(resolve, 30));
  out.checks.analytics_persisted = disclosure() === opened && cards().length === cardCount;
  // Maki boss: harness badge and model badge render like the other harnesses.
  api["/api/hierarchy"] = { projects: [{ name: "Project", orphans: [], bosses: [{ harness: "maki", model: "claude-opus-5-5",
    id: "session-maki|boss", session_id: "session-maki", agent_id: "boss", label: "Maki Boss", status: "active", running: true, events: [], children: [] }] }] };
  await ctx.tick();
  await new Promise((resolve) => setTimeout(resolve, 40));
  const makiCard = cards().find((card) => card.dataset.agentKey === "session-maki");
  out.checks.maki_boss = makiCard?.querySelector('.sw-harness-badge[data-harness="maki"]')?.textContent === "Maki"
    && makiCard.querySelector(".sw-model-badge")?.textContent === "claude-opus-5-5";
  // No visible sessions: the live section explains itself instead of rendering nothing.
  api["/api/hierarchy"] = { projects: [] };
  await ctx.tick();
  await new Promise((resolve) => setTimeout(resolve, 40));
  const note = root.querySelector(".sw-live-note");
  out.checks.live_empty_note = !!note && !note.hidden && !!note.querySelector(".v2-empty") && cards().length === 0;
  spec.unmount();
}
run().then(() => process.stdout.write(JSON.stringify(out), () => process.exit(0))).catch((error) => {
  out.errors.push("scenario: " + error.stack); process.stdout.write(JSON.stringify(out), () => process.exit(1));
});

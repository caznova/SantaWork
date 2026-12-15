"""Regression test: the Overview "Running now" topology tree must show pending work.

dashboard/v2/static/tabs/overview.js renders the running-now section as an indented
tree (project → boss → subagents / pipeline groups → workers & script tasks) built
from /api/hierarchy, which folds every pipeline task — running AND pending — under
its boss. This test runs the REAL overview.js (and the real app.js it shares V2 with)
under node with a fake DOM, feeds it fixture payloads in the exact shape the live
endpoints return, and asserts:

* pending pipeline tasks render as rows with word "pending"/"blocked" (never dropped),
* each row links to #/swarm?agent=<id> using the Swarm page's card id scheme
  (boss → session_id, children → node_id || id, pending-without-card → pipeline_id),
* a finished boss older than 10 minutes is hidden with an "N finished hidden" note,
* the "Queued work" KPI equals the number of pending rows shown,
* project collapse persists to localStorage and hides its children,
* keyboard focus survives a 5 s re-render (same data-ov-key re-focused).

Point V2_OVERVIEW_JS_UNDER_TEST at another overview.js copy to test that file instead.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "dashboard" / "v2" / "static" / "app.js"
OVERVIEW_JS = Path(
    os.environ.get("V2_OVERVIEW_JS_UNDER_TEST")
    or (ROOT / "dashboard" / "v2" / "static" / "tabs" / "overview.js")
)

# Fake DOM + fixture API + scenario, executed by `node -e`. document.readyState stays
# "loading" so app.js's boot() never runs; only its V2 namespace (fmt/ui/api) is used.
# The fake DOM implements just enough: parent chains for closest(), focus bookkeeping,
# and a [data-ov-key="…"] querySelector — the selectors overview.js actually uses.
HARNESS_JS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");

const out = { ok: false, errors: [], checks: {} };
process.on("uncaughtException", (e) => {
  out.errors.push("uncaught: " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e)));
});
// overview.js uses CSS.escape for its [data-ov-key] lookups; node has no CSS global.
globalThis.CSS = { escape: (s) => String(s).replace(/[^a-zA-Z0-9_ -￿-]/g, "\\$&") };

function makeText(text) { return { nodeType: 3, textContent: String(text) }; }

const doc = { readyState: "loading", title: "", activeElement: null, hidden: false };

function makeEl(tag) {
  const node = {
    nodeType: 1,
    tagName: String(tag || "div").toUpperCase(),
    children: [],
    attrs: {},
    dataset: {},
    style: {},
    hidden: false,
    id: "",
    className: "",
    innerHTML: "",
    parent: null,
    appendChild(c) { if (c && c.nodeType) { c.parent = node; node.children.push(c); } return c; },
    append(...cs) {
      for (const c of cs) { if (c == null) continue; node.appendChild(c.nodeType ? c : makeText(c)); }
    },
    remove() {
      if (node.parent) {
        const i = node.parent.children.indexOf(node);
        if (i >= 0) node.parent.children.splice(i, 1);
        node.parent = null;
      }
    },
    prepend(...cs) {
      for (const c of cs.slice().reverse()) {
        if (c == null) continue;
        c.parent = node;
        node.children.unshift(c.nodeType ? c : makeText(c));
      }
    },
    setAttribute(k, v) { node.attrs[k] = String(v); if (k === "id") node.id = String(v); },
    getAttribute(k) { return k in node.attrs ? node.attrs[k] : null; },
    removeAttribute(k) { delete node.attrs[k]; },
    hasAttribute(k) { return k in node.attrs; },
    addEventListener(ev, fn) { (node._listeners = node._listeners || {})[ev] = fn; },
    removeEventListener() {},
    click() { if (node._listeners && node._listeners.click) node._listeners.click({ currentTarget: node, stopPropagation() {} }); },
    focus() { doc.activeElement = node; },
    blur() { if (doc.activeElement === node) doc.activeElement = null; },
    closest(sel) {
      const cls = sel.startsWith(".") ? sel.slice(1) : null;
      let n = node;
      while (n) {
        if (cls && n.classList && n.classList.contains(cls)) return n;
        n = n.parent;
      }
      return null;
    },
    querySelector(sel) {
      const m = /^\[data-ov-key="(.*)"\]$/.exec(String(sel));
      if (!m) return null;
      const key = m[1].replace(/\\(.)/g, "$1");
      const find = (n) => {
        for (const c of n.children || []) {
          if (c.attrs && c.attrs["data-ov-key"] === key) return c;
          const hit = find(c);
          if (hit) return hit;
        }
        return null;
      };
      return find(node);
    },
    querySelectorAll() { return []; },
    getBoundingClientRect() { return { left: 0, right: 0, top: 0, bottom: 0, width: 0, height: 0 }; },
    get textContent() { return node.children.length ? node.children.map((c) => c.textContent).join("") : (node._text != null ? node._text : ""); },
    set textContent(v) {
      const old = node.children;
      node.children = [];
      node._text = String(v);
      for (const c of old) c.parent = null;
    },
  };
  const classes = new Set();
  // className and classList share one Set, like a real element.
  Object.defineProperty(node, "className", {
    get: () => Array.from(classes).join(" "),
    set: (v) => {
      classes.clear();
      String(v).split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
    },
  });
  node.classList = {
    add: (...cs) => cs.forEach((c) => classes.add(c)),
    remove: (...cs) => cs.forEach((c) => classes.delete(c)),
    toggle(c, force) {
      const want = force === undefined ? !classes.has(c) : Boolean(force);
      if (want) classes.add(c); else classes.delete(c);
      return want;
    },
    contains: (c) => classes.has(c),
  };
  node.className = "";
  return node;
}

doc.createElement = (t) => makeEl(t);
doc.createTextNode = makeText;
doc.getElementById = () => null;
doc.querySelector = () => null;
doc.querySelectorAll = () => [];
doc.documentElement = makeEl("html");
doc.body = makeEl("body");
doc.addEventListener = () => {};
doc.removeEventListener = () => {};

const storage = {};
const win = {
  document: doc,
  localStorage: {
    getItem: (k) => (k in storage ? storage[k] : null),
    setItem: (k, v) => { storage[k] = String(v); },
    removeItem: (k) => { delete storage[k]; },
  },
  location: { hash: "" },
  history: { pushState() {}, replaceState() {} },
  matchMedia: () => ({ matches: false, media: "", addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }),
  requestAnimationFrame: (cb) => setTimeout(() => cb(Date.now()), 0),
  addEventListener() {},
  removeEventListener() {},
  innerWidth: 1280,
  innerHeight: 800,
};
for (const [k, v] of Object.entries({
  window: win, document: doc, localStorage: win.localStorage,
  location: win.location, history: win.history, matchMedia: win.matchMedia,
  requestAnimationFrame: win.requestAnimationFrame, cancelAnimationFrame: () => {},
})) {
  Object.defineProperty(globalThis, k, { value: v, configurable: true, writable: true });
}

try {
  vm.runInThisContext(fs.readFileSync(process.env.APPJS_PATH, "utf8"), { filename: process.env.APPJS_PATH });
} catch (e) {
  out.errors.push("load app.js: " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e)));
}
// overview.js references bare `V2`; top-level const bindings do not leak between
// vm.runInThisContext scripts, so expose the real V2 namespace globally.
globalThis.V2 = globalThis.window.V2;

/* ── fixture payloads in the exact shape the live endpoints return ── */
const T = 1792000000;
const ENC = encodeURIComponent;
const FIXTURES = {
  "/api/status": {
    time: T,
    workers: [
      { id: "w-running", title: "Do things", status: "running", type: "llm_worker", model: "a/gpt-6",
        duration_ms: 90000, pid: 111, pipeline: "pipe-one", pipeline_id: "pipe_one",
        launch_cwd: "/x", launch_session: "sess-a-full" },
      { id: "w-running2", title: "Also running", status: "running", type: "llm_worker", model: "a/gpt-6",
        duration_ms: 60000, pid: 112, pipeline: "pipe-one", pipeline_id: "pipe_one",
        launch_cwd: "/x", launch_session: "sess-a-full" },
      { id: "w-pending", title: "Wait for it", status: "pending", type: "llm_worker", model: null,
        duration_ms: 0, pid: null, pipeline: "pipe-one", pipeline_id: "pipe_one",
        launch_cwd: "/x", launch_session: "sess-a-full" },
      { id: "w-blocked", title: "Stuck task", status: "pending", type: "script_only", model: null,
        duration_ms: 0, pid: null, pipeline: "pipe-two", pipeline_id: "pipe_two",
        launch_cwd: "/y", launch_session: "sess-b-full" },
    ],
    services: {
      code_index: { status: "online", latency_ms: 5 },
      skill_resolver: { status: "online", latency_ms: 6 },
      worker_memory: { status: "online", latency_ms: 7 },
    },
    observability: { loops_detected: false, recent_events: 3, latest_event: null },
  },
  "/api/hierarchy": {
    projects: [
      { name: "SantaClaude", bosses: [
        {
          id: "sess-a-full|sess-a", session_id: "sess-a", agent_id: "sess-a", label: "11:Boss A",
          model: "claude-opus-5-5", status: "active", running: false,
          first_seen: T - 1200, last_seen: T - 10, events: [],
          children: [
            { id: "sess-a-full|sub-1", session_id: "sess-a-full", agent_id: "sub-1", kind: "subagent",
              label: "Explore", role: "subagent", model: "claude-haiku", status: "active", running: true,
              first_seen: T - 300, last_seen: T - 5, events: [] },
            { id: "w-running", node_id: "sess-a-full|sess-a:w-w-running", label: "w-running:Do things",
              kind: "swarm", status: "running", model: "a/gpt-6", pipeline: "pipe-one",
              pipeline_id: "pipe_one", duration_ms: 90000, events: [] },
            { id: "w-running2", node_id: null, label: "w-running2:Also running",
              kind: "swarm", status: "running", model: "a/gpt-6", pipeline: "pipe-one",
              pipeline_id: "pipe_one", duration_ms: 60000, events: [] },
            { id: "w-pending", label: "w-pending:Wait for it", kind: "swarm", status: "pending",
              model: null, pipeline: "pipe-one", pipeline_id: "pipe_one", duration_ms: 0 },
          ],
        },
        {
          id: "sess-old-full|sess-old", session_id: "sess-old", agent_id: "sess-old", label: "99:Old boss",
          model: "claude-opus-5-5", status: "idle", first_seen: T - 7200, last_seen: T - 3000,
          events: [], children: [],
        },
      ]},
      { name: "DemoApp", bosses: [
        {
          id: "sess-b-full|sess-b", session_id: "sess-b", agent_id: "sess-b", label: "18:DemoApp boss",
          model: "claude-opus-5-5", status: "active", running: false,
          first_seen: T - 3600, last_seen: T - 30, events: [],
          children: [
            { id: "w-blocked", label: "w-blocked:Stuck task", kind: "script", status: "pending",
              model: null, pipeline: "pipe-two", pipeline_id: "pipe_two", duration_ms: 0 },
          ],
        },
      ]},
    ],
    window_s: 3600,
    generated_at: T,
  },
  "/api/svc/knowledge/overview": { queue: [] },
};

// overview.js only needs V2 (loaded above); take over its registration + API surface.
const V2 = globalThis.window.V2;
let registered = null;
let useHierarchy = true;
V2.register = (spec) => { registered = spec; };
V2.api.get = async (path) => {
  if (path === "/api/hierarchy" && !useHierarchy) throw new Error("hierarchy unavailable");
  if (!(path in FIXTURES)) throw new Error("no fixture for " + path);
  return JSON.parse(JSON.stringify(FIXTURES[path]));
};

function walk(node) {
  const acc = [];
  const rec = (n) => { for (const c of n.children || []) { acc.push(c); rec(c); } };
  rec(node);
  return acc;
}
const clsOf = (n) => String(n.className || (n.attrs && n.attrs.class) || "");
const text = (n) => String(n.textContent || "");
const hasClass = (n, cls) => Boolean(n.classList && n.classList.contains(cls));
const rowsOf = (root) => walk(root).filter((n) => hasClass(n, "ov-row"));
const rowWith = (root, needle) => rowsOf(root).find((n) => text(n).includes(needle));
const rowKey = (n) => (n && n.attrs && n.attrs["data-ov-key"]) || null;
const statusWord = (row) => {
  const s = walk(row).find((n) => hasClass(n, "v2-status"));
  // V2.ui.status renders glyph + word ("○ pending"); the word is what rows are asserted on.
  return s ? text(s).replace(/^[●▲■○◐]\s*/, "") : null;
};
const labelTitle = (row) => {
  const l = walk(row).find((n) => hasClass(n, "ov-row-label"));
  if (!l) return "";
  return (l.attrs && l.attrs.title) || l.title || "";  // DOM .title reflects the title attribute
};
const kpiValue = (root, label) => {
  for (const card of walk(root).filter((n) => hasClass(n, "ov-metric"))) {
    const head = card.children.find((c) => hasClass(c, "ov-metric-label"));
    if (head && text(head) === label) {
      const val = card.children.find((c) => hasClass(c, "kpi-value"));
      return val ? Number(text(val).replace(/,/g, "")) : null;
    }
  }
  return null;
};

function step(name, fn) {
  try { fn(); } catch (e) {
    out.errors.push(name + ": " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e)));
  }
}

async function scenario() {
  try {
    vm.runInThisContext(fs.readFileSync(process.env.OVERVIEW_PATH, "utf8"), { filename: process.env.OVERVIEW_PATH });
  } catch (e) {
    out.errors.push("load overview.js: " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e)));
    return;
  }
  out.checks.registered = Boolean(registered && registered.id === "overview");
  if (!registered) return;

  const pollFns = [];
  const ctx = {
    params: {},
    setParams() {},
    setFreshness() {},
    poll(fn) { pollFns.push(fn); },
    toast() {}, announce() {},
    confirm: async () => true,
  };
  const root = makeEl("div");
  step("mount", () => registered.mount(root, ctx));
  if (!pollFns.length) { out.errors.push("mount never registered a poll"); return; }
  await pollFns[0]().catch((e) => out.errors.push("first load: " + String(e)));
  await new Promise((r) => setTimeout(r, 20));

  const rows = rowsOf(root);
  const words = rows.map((r) => statusWord(r));
  out.checks.row_count = rows.length;
  out.checks.has_pending_word = words.some((w) => w === "pending");
  out.checks.has_blocked_word = words.some((w) => w === "blocked");
  out.checks.has_running_word = words.some((w) => w && w.includes("running"));

  const runRow = rowWith(root, "w-running:");
  const pendingRow = rowWith(root, "w-pending");
  const blockedRow = rowWith(root, "w-blocked");
  const bossRow = rowWith(root, "11:Boss A");
  const subRow = rowWith(root, "Explore");
  const run2Row = rows.find((r) => text(r).includes("w-running2:"));
  out.checks.running2_present = Boolean(run2Row);
  out.checks.running2_href = run2Row ? run2Row.href : null;
  out.checks.running2_says_not_started = run2Row ? labelTitle(run2Row).includes("Not started") : null;
  out.checks.pending_row_present = Boolean(pendingRow);
  out.checks.pending_row_href = pendingRow ? pendingRow.href : null;
  out.checks.pending_row_title_has_not_started = pendingRow ? labelTitle(pendingRow).includes("Not started") : false;
  out.checks.pending_row_waits_on = pendingRow ? labelTitle(pendingRow).includes("Waiting on w-running") : false;
  out.checks.running_row_href = runRow ? runRow.href : null;
  out.checks.running_row_href_ok = Boolean(runRow) && runRow.href === "#/swarm?agent=" + ENC("sess-a-full|sess-a:w-w-running");
  out.checks.boss_row_href_ok = Boolean(bossRow) && bossRow.href === "#/swarm?agent=sess-a";
  out.checks.subagent_row_href_ok = Boolean(subRow) && subRow.href === "#/swarm?agent=" + ENC("sess-a-full|sub-1");
  out.checks.blocked_row_word = blockedRow ? statusWord(blockedRow) : null;

  out.checks.pipeline_group_row = rows.some((r) => clsOf(r).includes("is-pipeline") && text(r).includes("pipe-one"));
  out.checks.kpi_queued = kpiValue(root, "Queued work");
  out.checks.kpi_queued_matches_rows = words.filter((w) => w === "pending" || w === "blocked").length;
  out.checks.old_boss_hidden = !rowWith(root, "Old boss");
  const hiddenNote = walk(root).find((n) => hasClass(n, "ov-tree-hidden"));
  out.checks.hidden_note = hiddenNote ? text(hiddenNote) : null;

  // No duplicate pipeline groups: the same pipeline must not render twice.
  const pipeRows = rowsOf(root).filter((n) => hasClass(n, "is-pipeline") && text(n).includes("pipe_two"));
  out.checks.duplicate_pipeline_groups = pipeRows.length;

  // Collapse the SantaClaude project: children disappear, state lands in localStorage.
  const projBtn = walk(root).find((n) => n.tagName === "BUTTON" && text(n).includes("SantaClaude"));
  out.checks.project_toggle_found = Boolean(projBtn);
  if (projBtn) {
    out.checks.project_expanded_before = projBtn.getAttribute("aria-expanded");
    step("collapse project", () => projBtn.click());
    // the click repaints the tree: read aria off the NEW toggle node
    const projBtnNew = rowsOf(root).find((n) => n.tagName === "BUTTON" && text(n).includes("SantaClaude"));
    out.checks.project_expanded_after = projBtnNew ? projBtnNew.getAttribute("aria-expanded") : null;
    out.checks.children_hidden_when_collapsed = !rowWith(root, "11:Boss A");
    out.checks.collapsed_persisted = (storage["santa.v2.overview.collapsedProjects"] || "").includes("SantaClaude");
    // Expand again for the focus test.
    step("expand project", () => projBtnNew && projBtnNew.click());
    out.checks.children_back_after_expand = Boolean(rowWith(root, "11:Boss A"));
  }

  // A 5 s re-render must keep the keyboard position on the same row.
  const runRow2 = rowWith(root, "w-running");
  if (runRow2) {
    step("focus running row", () => runRow2.focus());
    const key = rowKey(runRow2);
    await pollFns[0]().catch((e) => out.errors.push("second load: " + String(e)));
    await new Promise((r) => setTimeout(r, 20));
    out.checks.focus_key_before = key;
    out.checks.focus_key_after = rowKey(doc.activeElement);
    out.checks.focus_preserved = Boolean(key) && rowKey(doc.activeElement) === key;
  }

  step("unmount", () => registered.unmount());

  // Fallback: with /api/hierarchy failing on a first load, pending work still
  // appears from /api/status. overview.js keeps last-good data per module, so
  // re-run the module source to clear that state before the outage.
  useHierarchy = false;
  try {
    vm.runInThisContext(fs.readFileSync(process.env.OVERVIEW_PATH, "utf8"), { filename: process.env.OVERVIEW_PATH });
  } catch (e) {
    out.errors.push("reload overview.js: " + String(e));
    return;
  }
  const pollFns2 = [];
  const ctx2 = { params: {}, setParams() {}, setFreshness() {}, poll(fn) { pollFns2.push(fn); }, toast() {}, announce() {}, confirm: async () => true };
  const root2 = makeEl("div");
  step("mount(outage)", () => registered.mount(root2, ctx2));
  if (pollFns2.length) {
    // A first load whose sources partly failed still renders the partial page, then
    // rethrows for the poller's exponential backoff — that rethrow is expected here.
    await pollFns2[0]().catch(() => {});
  }
  await new Promise((r) => setTimeout(r, 20));
  const fbRows = rowsOf(root2);
  // Raw /api/status workers carry a title, not the hierarchy's "id:title" label.
  out.checks.fallback_pending_present = fbRows.some((r) => text(r).includes("Wait for it") && statusWord(r) === "pending");
  out.checks.fallback_kpi_queued = kpiValue(root2, "Queued work");
  out.checks.collapsed_storage_value = storage["santa.v2.overview.collapsedProjects"] || null;
  step("unmount(outage)", () => registered.unmount());

  // ── Inline triage + collapsible service health strip ──
  useHierarchy = true;
  const posts = [];
  V2.api.post = async (path, body) => { posts.push({ path, body }); return {}; };
  const toasts = [];
  let confirmOpts = null;
  FIXTURES["/api/svc/knowledge/overview"] = {
    queue: [{ proposal_id: "kp_0123456789abcdef", text: "Keep the retry rule", why: "Seen three times", received_at: T - 300 }],
  };
  try {
    vm.runInThisContext(fs.readFileSync(process.env.OVERVIEW_PATH, "utf8"), { filename: process.env.OVERVIEW_PATH });
  } catch (e) {
    out.errors.push("reload overview.js (triage): " + String(e));
    return;
  }
  const pollFns3 = [];
  const actionsEl = makeEl("div");
  const ctx3 = {
    params: {}, setParams() {}, setFreshness() {}, poll(fn) { pollFns3.push(fn); },
    toast(msg, opts) { toasts.push({ msg, opts }); }, announce() {},
    confirm: async (opts) => { confirmOpts = opts; return true; },
    actions: actionsEl,
  };
  const root3 = makeEl("div");
  step("mount(triage)", () => registered.mount(root3, ctx3));
  if (!pollFns3.length) { out.errors.push("triage mount never registered a poll"); return; }
  await pollFns3[0]().catch((e) => out.errors.push("triage load: " + String(e)));
  await new Promise((r) => setTimeout(r, 20));

  const quick = walk(actionsEl).find((n) => n.tagName === "A");
  out.checks.quick_action_href = quick ? quick.href : null;
  const buttons = (label) => walk(root3).filter((n) => n.tagName === "BUTTON" && text(n) === label);
  out.checks.triage_approve = buttons("Approve").length;
  out.checks.triage_reject = buttons("Reject").length;
  const review = walk(root3).find((n) => n.tagName === "A" && text(n) === "Review");
  out.checks.review_href = review ? review.href : null;

  // All services healthy: the table stays collapsed behind Details ▸.
  const wrap3 = walk(root3).find((n) => hasClass(n, "ov-service-table-wrap"));
  out.checks.svc_collapsed_when_healthy = Boolean(wrap3) && wrap3.hidden === true;
  const toggle3 = walk(root3).find((n) => n.tagName === "BUTTON" && hasClass(n, "ov-svc-toggle"));
  out.checks.svc_toggle_found = Boolean(toggle3);
  out.checks.svc_toggle_text_collapsed = toggle3 ? text(toggle3) : null;
  if (toggle3) {
    step("expand services", () => toggle3.click());
    out.checks.svc_expanded_after_click = Boolean(wrap3) && wrap3.hidden === false;
  }

  // Approve posts the decision at once and refreshes.
  const approve = buttons("Approve")[0];
  if (approve) {
    step("approve proposal", () => approve.click());
    await new Promise((r) => setTimeout(r, 30));
  }
  out.checks.approve_post = posts.length ? JSON.parse(JSON.stringify(posts[0])) : null;
  out.checks.approve_toast = toasts.length ? toasts[0].msg : null;

  // Reject is confirm()-gated with outcome-labelled buttons, then posts too.
  const reject = buttons("Reject")[0];
  if (reject) {
    step("reject proposal", () => reject.click());
    await new Promise((r) => setTimeout(r, 30));
  }
  out.checks.reject_post = posts.length > 1 ? JSON.parse(JSON.stringify(posts[1])) : null;
  out.checks.reject_toast = toasts.length > 1 ? toasts[1].msg : null;
  out.checks.reject_confirm = confirmOpts;

  // One service down: the table auto-expands without a click.
  FIXTURES["/api/status"].services.skill_resolver = { status: "offline", latency_ms: null, error: "connection refused" };
  await pollFns3[0]().catch((e) => out.errors.push("offline load: " + String(e)));
  await new Promise((r) => setTimeout(r, 20));
  const wrap4 = walk(root3).find((n) => hasClass(n, "ov-service-table-wrap"));
  out.checks.svc_auto_expanded_when_offline = Boolean(wrap4) && wrap4.hidden === false;
  const toggle4 = walk(root3).find((n) => n.tagName === "BUTTON" && hasClass(n, "ov-svc-toggle"));
  out.checks.svc_toggle_text_expanded = toggle4 ? text(toggle4) : null;
  step("unmount(triage)", () => registered.unmount());

  // ── Goal cards: Delete only on paused goals, confirm-gated, single-flight ──
  FIXTURES["/api/svc/goals/list"] = { goals: [
    { id: "g-paused", title: "Paused goal", status: "paused" },
    { id: "g-blocked", title: "Blocked goal", status: "blocked" },
    { id: "g-active", title: "Active goal", status: "active" },
  ]};
  const goalGet = V2.api.get;
  let goalLoads = 0;
  V2.api.get = async (path, q) => { if (path === "/api/svc/goals/list") goalLoads++; return goalGet(path, q); };
  vm.runInThisContext(fs.readFileSync(process.env.OVERVIEW_PATH, "utf8"), { filename: process.env.OVERVIEW_PATH });
  const gPosts = [];
  const gToasts = [];
  let gConfirm = null;
  let gAnswer = false;
  const pollFns5 = [];
  const ctx5 = {
    params: {}, setParams() {}, setFreshness() {}, poll(fn) { pollFns5.push(fn); },
    toast(msg, opts) { gToasts.push({ msg, kind: opts && opts.kind }); }, announce() {},
    confirm: async (opts) => { gConfirm = opts; return gAnswer; },
  };
  const root5 = makeEl("div");
  step("mount(goals)", () => registered.mount(root5, ctx5));
  await pollFns5[0]().catch((e) => out.errors.push("goals load: " + String(e)));
  await new Promise((r) => setTimeout(r, 20));
  const goalCards = walk(root5).filter((n) => hasClass(n, "ov-goal-card"));
  out.checks.goal_delete_by_card = goalCards.map((c) => walk(c).filter((n) => n.tagName === "BUTTON" && text(n) === "Delete").length);
  const del = walk(goalCards[0] || root5).find((n) => n.tagName === "BUTTON" && text(n) === "Delete");
  out.checks.goal_delete_aria = del ? del.getAttribute("aria-label") : null;
  let release;
  V2.api.post = (path, body) => { gPosts.push({ path, body }); return new Promise((res, rej) => { release = { res, rej }; }); };
  if (del) {
    del.click();
    await new Promise((r) => setTimeout(r, 10));
    out.checks.goal_cancel_posts = gPosts.length;
    out.checks.goal_cancel_reenabled = del.disabled === false;
    out.checks.goal_confirm = gConfirm;
    gAnswer = true;
    del.click(); del.click();
    await new Promise((r) => setTimeout(r, 10));
    out.checks.goal_pending_posts = gPosts.length;
    out.checks.goal_pending_disabled = del.disabled === true;
    release.rej(new Error("boom"));
    await new Promise((r) => setTimeout(r, 10));
    out.checks.goal_error_reenabled = del.disabled === false;
    out.checks.goal_error_toast = gToasts.at(-1) || null;
    const loadsBefore = goalLoads;
    del.click();
    await new Promise((r) => setTimeout(r, 10));
    release.res({ ok: true });
    await new Promise((r) => setTimeout(r, 30));
    out.checks.goal_delete_post = gPosts.at(-1);
    out.checks.goal_success_toast = gToasts.at(-1) || null;
    out.checks.goal_refreshed = goalLoads > loadsBefore;
  }
  step("unmount(goals)", () => registered.unmount());
}

function finish() {
  out.ok = out.errors.length === 0;
  process.stdout.write(JSON.stringify(out, null, 2), () => process.exit(0));
}
scenario().then(finish).catch((e) => {
  out.errors.push("scenario: " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e)));
  finish();
});
"""

@unittest.skipUnless(shutil.which("node"), "node is not on PATH — cannot run the real overview.js")
class TestV2OverviewTopologyTree(unittest.TestCase):
    """The Overview tree shows running AND pending work and links to Swarm cards."""

    @classmethod
    def setUpClass(cls) -> None:
        env = dict(os.environ, APPJS_PATH=str(APP_JS), OVERVIEW_PATH=str(OVERVIEW_JS))
        proc = subprocess.run(
            ["node", "-e", HARNESS_JS],
            capture_output=True, text=True, env=env, timeout=60,
        )
        try:
            cls.result = json.loads(proc.stdout)
        except json.JSONDecodeError:
            cls.fail(
                f"node harness produced no JSON (exit {proc.returncode})\n"
                f"--- stderr ---\n{proc.stderr}\n--- stdout ---\n{proc.stdout}"
            )

    def test_no_exceptions(self) -> None:
        self.assertEqual(
            self.result["errors"], [],
            "overview.js threw while rendering:\n" + "\n".join(self.result["errors"]),
        )

    def test_tab_registered_and_rows_rendered(self) -> None:
        checks = self.result["checks"]
        self.assertTrue(checks["registered"])
        self.assertGreaterEqual(checks["row_count"], 6)

    def test_pending_rows_appear_with_status_words(self) -> None:
        checks = self.result["checks"]
        self.assertTrue(checks["has_pending_word"], "queued task must show as 'pending'")
        self.assertTrue(checks["has_blocked_word"], "queued task with nothing running must show as 'blocked'")
        self.assertTrue(checks["has_running_word"])

    def test_rows_link_with_swarm_card_ids(self) -> None:
        checks = self.result["checks"]
        self.assertTrue(checks["running_row_href_ok"],
                        f"worker link must use node_id: {checks['running_row_href']}")
        self.assertTrue(checks["boss_row_href_ok"], "boss link must use session_id")
        self.assertTrue(checks["subagent_row_href_ok"], "subagent link must use node_id")

    def test_running_worker_without_node_id_links_by_task_id(self) -> None:
        # Live hierarchies sometimes omit node_id for a RUNNING worker (its hook node
        # aged out of the graph). It has a card and must link by task id, never as
        # "Not started" — that anchor is for tasks that have not started yet.
        checks = self.result["checks"]
        self.assertTrue(checks["running2_present"])
        self.assertEqual(checks["running2_href"], "#/swarm?agent=w-running2")
        self.assertFalse(checks["running2_says_not_started"])

    def test_pending_row_anchors_pipeline_and_says_not_started(self) -> None:
        checks = self.result["checks"]
        self.assertTrue(checks["pending_row_present"])
        self.assertEqual(checks["pending_row_href"], "#/swarm?agent=pipe_one")
        self.assertTrue(checks["pending_row_title_has_not_started"])
        self.assertTrue(checks["pending_row_waits_on"])

    def test_pipeline_group_row_shows_pipeline_name(self) -> None:
        checks = self.result["checks"]
        self.assertTrue(checks["pipeline_group_row"])
        self.assertEqual(checks["duplicate_pipeline_groups"], 1,
                         "the same pipeline must not render as two groups")

    def test_kpi_queued_matches_pending_rows(self) -> None:
        checks = self.result["checks"]
        self.assertEqual(checks["kpi_queued"], checks["kpi_queued_matches_rows"])
        self.assertEqual(checks["kpi_queued"], 2)

    def test_finished_boss_hidden_with_note(self) -> None:
        checks = self.result["checks"]
        self.assertTrue(checks["old_boss_hidden"], "boss idle > 10 min must be hidden")
        self.assertIn("1 finished hidden", checks["hidden_note"] or "")

    def test_project_collapse_persists_and_restores(self) -> None:
        checks = self.result["checks"]
        self.assertTrue(checks["project_toggle_found"])
        self.assertEqual(checks["project_expanded_before"], "true")
        self.assertEqual(checks["project_expanded_after"], "false")
        self.assertTrue(checks["children_hidden_when_collapsed"])
        self.assertTrue(checks["collapsed_persisted"],
                        f"localStorage must keep the collapsed project: {checks.get('collapsed_storage_value')}")
        self.assertTrue(checks["children_back_after_expand"])

    def test_focus_survives_rerender(self) -> None:
        checks = self.result["checks"]
        self.assertTrue(checks.get("focus_preserved"),
                        f"focus moved: {checks.get('focus_key_before')} -> {checks.get('focus_key_after')}")

    def test_pending_survives_hierarchy_outage(self) -> None:
        checks = self.result["checks"]
        self.assertTrue(checks["fallback_pending_present"],
                        "pending rows must come from /api/status when /api/hierarchy fails")
        self.assertEqual(checks["fallback_kpi_queued"], 2)

    def test_header_quick_action_new_chat(self) -> None:
        checks = self.result["checks"]
        self.assertEqual(checks["quick_action_href"], "#/chat?new=1")

    def test_inline_triage_approve_posts_review(self) -> None:
        checks = self.result["checks"]
        self.assertEqual(checks["triage_approve"], 1, "proposals in Needs action must render an Approve button")
        self.assertEqual(checks["triage_reject"], 1, "proposals in Needs action must render a Reject button")
        self.assertEqual(checks["review_href"], "#/knowledge?id=kp_0123456789abcdef")
        self.assertEqual(checks["approve_post"], {
            "path": "/api/svc/knowledge/review",
            "body": {"proposal_id": "kp_0123456789abcdef", "verdict": "approve"},
        })
        self.assertIn("Approved proposal", checks["approve_toast"] or "")

    def test_inline_triage_reject_confirms_with_outcome_labels(self) -> None:
        checks = self.result["checks"]
        confirm = checks["reject_confirm"] or {}
        self.assertEqual(confirm.get("title"), "Reject proposal?")
        self.assertEqual(confirm.get("confirmLabel"), "Reject proposal")
        self.assertEqual(confirm.get("cancelLabel"), "Keep")
        self.assertTrue(confirm.get("danger"))
        self.assertEqual(checks["reject_post"], {
            "path": "/api/svc/knowledge/review",
            "body": {"proposal_id": "kp_0123456789abcdef", "verdict": "reject"},
        })
        self.assertIn("Rejected proposal", checks["reject_toast"] or "")

    def test_service_health_collapsed_by_default_and_toggles(self) -> None:
        checks = self.result["checks"]
        self.assertTrue(checks["svc_toggle_found"])
        self.assertTrue(checks["svc_collapsed_when_healthy"], "healthy services must stay behind the toggle")
        self.assertEqual(checks["svc_toggle_text_collapsed"], "Details ▸")
        self.assertTrue(checks["svc_expanded_after_click"])

    def test_service_health_auto_expands_when_offline(self) -> None:
        checks = self.result["checks"]
        self.assertTrue(checks["svc_auto_expanded_when_offline"],
                        "an offline service must force the table open")
        self.assertEqual(checks["svc_toggle_text_expanded"], "Hide ▾")

    def test_goal_delete_only_paused_confirmed_single_flight(self) -> None:
        checks = self.result["checks"]
        self.assertEqual(checks["goal_delete_by_card"], [1, 0, 0], "Delete only on paused goals")
        self.assertEqual(checks["goal_delete_aria"], "Delete goal Paused goal")
        confirm = checks["goal_confirm"] or {}
        self.assertEqual(confirm.get("title"), "Delete goal?")
        self.assertIn("Permanently delete", confirm.get("body", ""))
        self.assertEqual(confirm.get("confirmLabel"), "Delete goal")
        self.assertTrue(confirm.get("danger"))
        self.assertEqual(checks["goal_cancel_posts"], 0, "cancel must send nothing")
        self.assertTrue(checks["goal_cancel_reenabled"])
        self.assertEqual(checks["goal_pending_posts"], 1, "double click while pending must post once")
        self.assertTrue(checks["goal_pending_disabled"])
        self.assertTrue(checks["goal_error_reenabled"])
        self.assertEqual(checks["goal_error_toast"]["kind"], "error")
        self.assertIn("boom", checks["goal_error_toast"]["msg"])
        self.assertEqual(checks["goal_delete_post"], {"path": "/api/svc/goals/delete", "body": {"goal_id": "g-paused"}})
        self.assertIn("Deleted goal", checks["goal_success_toast"]["msg"])
        self.assertTrue(checks["goal_refreshed"], "success must refresh the goal list")


if __name__ == "__main__":
    unittest.main()

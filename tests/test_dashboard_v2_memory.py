"""Regression: the Memory tab's buttons must respond to a real (lowercase) DOM "click".

dashboard/v2/static/tabs/memory.js builds its buttons with a local `make()` helper that turns an
`onClick` attribute into `node.addEventListener(key.slice(2), handler)`. `"onClick".slice(2)` is
"Click" -- and DOM event names are case-sensitive, so a browser dispatching "click" never reaches
that listener. Add memory, Export, Semantic/Keyword, Retry, Forget, Edit, Copy, Approve, Reject,
Previous/Next and every drawer button were dead. Row clicks use a literal "click" listener and are
not affected (kept here as a control).

This test runs the REAL app.js and the REAL memory.js under node against a fake DOM whose
addEventListener / dispatchEvent are CASE-SENSITIVE, like a browser's. Only I/O boundaries are
faked: V2.api.get / V2.api.post (the network) and the shell's ctx (toast / confirm / poll).
Overview summary and one memory row ("m1") are served as fixtures. Layout follows
tests/test_dashboard_v2_overview.py (node -e harness, JSON report, assertions in Python).

Point V2_MEMORY_JS_UNDER_TEST at another memory.js copy to test that file instead.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "dashboard" / "v2" / "static" / "app.js"
MEMORY_JS = Path(
    os.environ.get("V2_MEMORY_JS_UNDER_TEST")
    or (ROOT / "dashboard" / "v2" / "static" / "tabs" / "memory.js")
)

# document.readyState stays "loading" so app.js's boot() never runs; only its V2 namespace is used.
DOM_JS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");

const out = { errors: [], checks: {} };
const trim = (e) => (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e));
process.on("uncaughtException", (e) => out.errors.push("uncaught: " + trim(e)));
process.on("unhandledRejection", (e) => out.errors.push("unhandled: " + trim(e)));

/* ── fake DOM: case-sensitive events that bubble ───────────────────────────── */
const listeners = new Map();        // node -> Map(exact event type -> [fn])
const registeredTypes = new Set();  // every event type anything ever listened for
let active = null;

function textNode(v) { return { nodeType: 3, textContent: String(v), parentElement: null }; }
function descendants(n) { return (n.children || []).flatMap((c) => [c, ...descendants(c)]); }
function classesOf(n) { return String(n.className || "").split(/\s+/).filter(Boolean); }

function simpleMatch(n, sel) {
  if (n.nodeType !== 1) return false;
  const m = sel.match(/^([a-z0-9]+)?((?:\.[\w-]+)*)((?:\[[^\]]+\])*)$/i);
  if (!m) return false;
  if (m[1] && n.tagName !== m[1].toUpperCase()) return false;
  for (const c of (m[2] || "").split(".").filter(Boolean)) if (!classesOf(n).includes(c)) return false;
  for (const a of (m[3] || "").match(/\[[^\]]+\]/g) || []) {
    if (n.getAttribute(a.slice(1, -1).split("=")[0]) === null) return false;
  }
  return true;
}
// Comma lists and descendant combinators ("tbody tr").
function matches(n, selector) {
  return selector.split(",").some((part) => {
    const parts = part.trim().split(/\s+/);
    if (!simpleMatch(n, parts[parts.length - 1])) return false;
    let cur = n.parentElement;
    for (let i = parts.length - 2; i >= 0; i--) {
      while (cur && !simpleMatch(cur, parts[i])) cur = cur.parentElement;
      if (!cur) return false;
      cur = cur.parentElement;
    }
    return true;
  });
}
function listen(target, type, fn) {
  registeredTypes.add(type);
  const m = listeners.get(target) || new Map();
  m.set(type, [...(m.get(type) || []), fn]);
  listeners.set(target, m);
}
function unlisten(target, type, fn) {
  const m = listeners.get(target);
  if (m) m.set(type, (m.get(type) || []).filter((f) => f !== fn));
}

function makeEl(tag) {
  const node = {
    nodeType: 1, tagName: String(tag).toUpperCase(), children: [], attrs: {}, dataset: {}, style: {},
    className: "", id: "", hidden: false, parentElement: null, value: "", disabled: false, checked: false,
    append(...items) { for (const i of items) if (i != null) this.appendChild(i.nodeType ? i : textNode(i)); },
    appendChild(i) {
      if (i.parentElement) i.remove();
      i.parentElement = this; this.children.push(i); this._text = null; return i;
    },
    insertAdjacentElement(position, el) {
      if (position !== "afterend") throw new Error("unsupported position: " + position);
      const parent = this.parentElement;
      el.parentElement = parent; parent.children.splice(parent.children.indexOf(this) + 1, 0, el); return el;
    },
    remove() { const p = this.parentElement; if (!p) return; p.children.splice(p.children.indexOf(this), 1); this.parentElement = null; },
    setAttribute(k, v) {
      this.attrs[k] = String(v);
      if (k === "id") this.id = String(v);
      if (k === "class") this.className = String(v);
      if (k.startsWith("data-")) this.dataset[k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = String(v);
    },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; },
    hasAttribute(k) { return k in this.attrs; },
    addEventListener(t, fn) { listen(this, t, fn); },
    removeEventListener(t, fn) { unlisten(this, t, fn); },
    // Exact-match type, bubbling from the target up through every ancestor, like a browser.
    dispatchEvent(ev) {
      ev.target = this;
      ev.preventDefault = ev.preventDefault || (() => {});
      ev.stopPropagation = () => { ev._stop = true; };
      for (let cur = this; cur && !ev._stop; cur = cur.parentElement) {
        ev.currentTarget = cur;
        for (const fn of (listeners.get(cur)?.get(ev.type) || []).slice()) fn(ev);
      }
      return true;
    },
    focus() { active = this; }, blur() { if (active === this) active = null; },
    querySelector(s) { return descendants(this).find((c) => matches(c, s)) || null; },
    querySelectorAll(s) { return descendants(this).filter((c) => matches(c, s)); },
    closest(s) { for (let c = this; c && c.nodeType === 1; c = c.parentElement) if (matches(c, s)) return c; return null; },
    contains(o) { return o === this || descendants(this).includes(o); },
    get textContent() { return this._text != null ? this._text : this.children.map((c) => c.textContent).join(""); },
    set textContent(v) { for (const c of this.children) c.parentElement = null; this.children = []; this._text = String(v); },
    get innerHTML() { return this._html ?? this.textContent; },
    set innerHTML(v) { for (const c of this.children) c.parentElement = null; this.children = []; this._html = String(v); this._text = ""; },
  };
  node.classList = {
    add: (...c) => { node.className = [...new Set([...classesOf(node), ...c])].join(" "); },
    remove: (...c) => { node.className = classesOf(node).filter((x) => !c.includes(x)).join(" "); },
    contains: (c) => classesOf(node).includes(c),
    toggle(c, f) { const on = f ?? !classesOf(node).includes(c); on ? node.classList.add(c) : node.classList.remove(c); return on; },
  };
  return node;
}

const ids = new Map();
const document = {
  readyState: "loading", hidden: false, documentElement: makeEl("html"), body: makeEl("body"),
  createElement: makeEl, createTextNode: textNode,
  getElementById: (id) => ids.get(id) || null,
  querySelector: () => null, querySelectorAll: () => [],
  addEventListener(t, fn) { listen(this, t, fn); },
  removeEventListener(t, fn) { unlisten(this, t, fn); },
};
Object.defineProperty(document, "activeElement", { get: () => active });
const store = new Map();
const localStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)) };
const location = { hash: "#/memory", origin: "http://localhost" };
const history = { pushState() {}, replaceState() {} };
const window = {
  document, location, history, localStorage, innerHeight: 900, innerWidth: 1280,
  addEventListener(t, fn) { listen(this, t, fn); },
  removeEventListener(t, fn) { unlisten(this, t, fn); },
};
for (const [k, v] of Object.entries({ document, window, location, history, localStorage, matchMedia: () => ({ matches: false }) })) {
  Object.defineProperty(globalThis, k, { value: v, configurable: true, writable: true });
}
for (const id of ["page", "page-actions", "page-search", "page-title", "live", "toasts", "overlays"]) {
  const e = makeEl(id === "page-search" ? "input" : "div"); e.id = id; ids.set(id, e);
}

"""

HARNESS_JS = DOM_JS + r"""
/* ── load the REAL app.js and memory.js ────────────────────────────────────── */
try {
  vm.runInThisContext(fs.readFileSync(process.env.APPJS_PATH, "utf8"), { filename: process.env.APPJS_PATH });
  // memory.js references a bare `V2`; top-level const bindings do not cross vm scripts.
  globalThis.V2 = window.V2;
  registeredTypes.clear();  // app.js legitimately listens for "DOMContentLoaded"; audit memory.js only
  vm.runInThisContext(fs.readFileSync(process.env.MEMORYJS_PATH, "utf8"), { filename: process.env.MEMORYJS_PATH });
} catch (e) { out.errors.push("load: " + trim(e)); }

/* ── the only faked boundary: the network, as V2.api.get / V2.api.post ─────── */
const MODE = process.env.MEMORY_API_MODE || "ok";   // ok | down
const M1 = {
  mem_id: "m1", text: "Always run the suite before merging", kind: "decision", status: "approved",
  project: "p1", revision: 1, created_at: 1700000000,
};
const OVERVIEW = { projects: ["p1"], summary: { active_memories: 1, pending_proposals: 0, approved_unindexed: 0 },
  project_breakdown: { p1: 1 }, kind_breakdown: { decision: 1 } };
const posts = [];
const gets = [];
window.V2.api.get = async (path, query) => {
  gets.push(path);
  if (MODE === "down") throw new Error("worker-memory connection refused");
  if (path.endsWith("/overview")) return JSON.parse(JSON.stringify(OVERVIEW));
  if (path.endsWith("/memories")) return { results: [JSON.parse(JSON.stringify(M1))], total: 1 };
  throw new Error("no fixture for " + path);
};
window.V2.api.post = async (path, body) => { posts.push([path, body]); return { ok: true }; };

/* ── helpers: find things the way a user would, click with a lowercase event ─ */
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const page = ids.get("page");
const overlays = ids.get("overlays");
const actions = ids.get("page-actions");
const toasts = [];
const confirms = [];
const params = {};
const ctx = {
  id: "memory", params, actions, root: page, setFreshness() {}, announce() {},
  toast(msg, o) { toasts.push({ msg, kind: o && o.kind }); },
  setParams(patch) { for (const [k, v] of Object.entries(patch)) { if (v == null || v === "") delete params[k]; else params[k] = String(v); } },
  // Like the shell's poller: run the loader now; a rejection only marks the page "stale".
  poll(fn) { Promise.resolve().then(fn).catch(() => {}); },
  // Declines, so Forget never reaches the delete POST.
  confirm: async (o) => { confirms.push(o); return false; },
};
const click = (n) => n.dispatchEvent({ type: "click" });                 // lowercase: what a browser fires
const buttonIn = (root, label) => root.querySelectorAll("button").find((b) => b.textContent === label) || null;
const drawers = () => overlays.querySelectorAll("aside");
const drawerTitled = (title) => drawers().find((d) =>
  d.getAttribute("aria-label") === title && d.querySelectorAll("h2").some((h) => h.textContent === title)) || null;

async function step(name, fn) {
  try { await fn(); } catch (e) { out.errors.push(name + ": " + trim(e)); }
}

async function run() {
  const spec = window.V2.tab("memory");
  out.checks.registered = Boolean(spec);
  if (!spec) return;
  await step("mount", async () => { spec.mount(page, ctx); await sleep(40); });
  out.checks.row_count = page.querySelectorAll("tbody tr").length;
  out.checks.error_shown = page.textContent.includes("Couldn't reach worker-memory");

  // 1. "Add memory": a lowercase click opens the titled drawer inside #overlays.
  await step("add", async () => {
    const add = buttonIn(actions, "Add memory");
    out.checks.add_button_found = Boolean(add);
    if (!add) return;
    click(add);
    out.checks.add_drawer_open = Boolean(drawerTitled("Add memory"));
    out.checks.add_drawer_in_overlays = drawers().length === 1 && overlays.contains(drawers()[0]);
    // The close button's glyph is set via innerHTML, so find it by its accessible name.
    const close = overlays.querySelectorAll("button").find((x) => x.getAttribute("aria-label") === "Close Add memory");
    out.checks.add_close_button_found = Boolean(close);
    if (close) click(close);
    out.checks.add_drawer_closed = drawers().length === 0;
  });

  // 2. "Semantic" with an empty query: info toast, no mode switch, no search POST.
  await step("semantic", async () => {
    const before = toasts.length;
    const semantic = buttonIn(page, "Semantic");
    out.checks.semantic_button_found = Boolean(semantic);
    if (!semantic) return;
    click(semantic);
    out.checks.semantic_toasts = toasts.slice(before);
    out.checks.semantic_mode_param = params.mode || null;
    out.checks.semantic_search_posts = posts.filter((p) => p[0].endsWith("/search")).length;
  });

  // 3. Row click (bubbles from a cell, as a real click does) opens the detail drawer.
  await step("row", async () => {
    const tr = page.querySelector("tbody tr");
    out.checks.row_found = Boolean(tr);
    if (!tr) return;
    click(tr.querySelector("td"));
    const detail = drawerTitled("Memory detail");
    out.checks.row_drawer_open = Boolean(detail);
    out.checks.row_drawer_has_text = Boolean(detail) && detail.textContent.includes(M1.text);
  });

  // 4. "Forget" in the detail drawer asks ctx.confirm; declining must not delete anything.
  await step("forget", async () => {
    const forget = buttonIn(overlays, "Forget");
    out.checks.forget_button_found = Boolean(forget);
    if (!forget) return;
    click(forget);
    await sleep(10);
    out.checks.confirm_calls = confirms.map((c) => ({ title: c.title, danger: c.danger, confirmLabel: c.confirmLabel }));
    out.checks.delete_posts = posts.filter((p) => p[0].endsWith("/delete")).length;
  });

  if (MODE === "ok") await step("drawer forms", async () => {
    const forms = out.checks.forms = {};
    const exercise = (label, confirmation) => {
      const form = overlays.querySelector("form");
      const primary = buttonIn(form, label);
      forms[label] = { types: form.querySelectorAll("button").map((b) => b.getAttribute("type")) };
      if (confirmation) {
        form.querySelector("textarea").value = "New memory text";
        const before = confirms.length;
        click(primary);
        forms[label].click_actions = confirms.slice(before).map((c) => c.title);
      }
      const before = confirms.length;
      form.dispatchEvent({ type: "submit", preventDefault() { forms[label].prevented = true; } });
      forms[label].submit_actions = confirms.slice(before).map((c) => c.title);
      click(buttonIn(form, "Cancel"));
    };
    click(buttonIn(overlays, "Edit"));
    exercise("Save revision", true);
    click(buttonIn(actions, "Add memory"));
    exercise("Create memory", true);
    click(buttonIn(actions, "Export"));
    exercise("Download JSON", false);
    await sleep(320);
    out.checks.late_skeleton = Boolean(page.querySelector(".v2-skeleton"));
  });
  out.checks.registered_event_types = [...registeredTypes].sort();
  out.checks.api_get_paths = gets;
  spec.unmount();
  if (MODE === "ok") await step("unmount with list pending", async () => {
    let resolveList, fresh = 0, loading;
    const get = V2.api.get;
    V2.api.get = (url) => url.endsWith("/memories") ? new Promise((r) => { resolveList = r; }) : get(url);
    page.textContent = "";
    spec.mount(page, { ...ctx, poll(fn) { loading = fn(); }, setFreshness() { fresh++; } });
    const oldRoot = page.children[0];
    spec.unmount();
    resolveList({ results: [M1], total: 1 }); await loading;
    out.checks.stale_render = fresh !== 0 || Boolean(oldRoot.querySelector("tbody"));
  });
}
run().then(() => process.stdout.write(JSON.stringify(out), () => process.exit(0)))
  .catch((e) => { out.errors.push("scenario: " + trim(e)); process.stdout.write(JSON.stringify(out), () => process.exit(1)); });
"""


def _run(mode: str = "ok") -> dict:
    env = dict(os.environ, APPJS_PATH=str(APP_JS), MEMORYJS_PATH=str(MEMORY_JS), MEMORY_API_MODE=mode)
    proc = subprocess.run(["node", "-e", HARNESS_JS], capture_output=True, text=True, env=env, timeout=30)
    assert proc.stdout, f"node harness produced no output (exit {proc.returncode}): {proc.stderr}"
    return json.loads(proc.stdout)


pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")


@pytest.fixture(scope="module")
def report() -> dict:
    result = _run("ok")
    # A harness/load/scenario exception is a broken test, not a behaviour verdict.
    assert result["errors"] == [], result["errors"]
    assert result["checks"]["registered"], result
    assert result["checks"]["row_count"] == 1, result["checks"]
    return result["checks"]


def test_lowercase_click_on_add_memory_opens_titled_drawer_in_overlays(report: dict) -> None:
    # Old behaviour: button() registers the handler via addEventListener("Click", ...) because
    # "onClick".slice(2) === "Click". The harness dispatches "click"; event names are
    # case-sensitive, so no listener runs, openCreate() is never called and no drawer exists.
    assert report["add_button_found"], report
    assert report["add_drawer_open"], report
    assert report["add_drawer_in_overlays"], report
    assert report["add_close_button_found"], report
    assert report["add_drawer_closed"], report


def test_semantic_with_empty_query_toasts_info_and_does_not_switch_mode(report: dict) -> None:
    # Old behaviour: the Semantic handler is registered as "Click", so a lowercase click does
    # nothing: toasts stays empty (the first assertion fails).
    assert report["semantic_button_found"], report
    assert report["semantic_toasts"] == [
        {"msg": "Enter a search query before using semantic search.", "kind": "info"}
    ], report
    assert report["semantic_mode_param"] is None, report
    assert report["semantic_search_posts"] == 0, report


def test_row_click_opens_detail_drawer_with_the_memory_text(report: dict) -> None:
    # Control: the row listener is a literal "click", so this passes on the old code too. It
    # proves the harness delivers lowercase clicks, so the failures above are the bug, not the DOM.
    assert report["row_found"], report
    assert report["row_drawer_open"], report
    assert report["row_drawer_has_text"], report


def test_forget_click_asks_for_confirmation_and_declining_deletes_nothing(report: dict) -> None:
    # Old behaviour: the Forget button exists (rendered by openDetail) but its handler is bound
    # to "Click"; the lowercase click never reaches forget(), so ctx.confirm is never called.
    assert report["forget_button_found"], report
    assert [c["title"] for c in report["confirm_calls"]] == ["Forget 1 memory"], report
    assert report["confirm_calls"][0]["danger"] is True, report
    assert report["delete_posts"] == 0, report


def test_every_listener_memory_js_registers_is_a_real_lowercase_dom_event(report: dict) -> None:
    # Guards the whole class, not just four buttons. Old code registers "Click" (from onClick).
    bad = [t for t in report["registered_event_types"] if t != t.lower()]
    assert bad == [], f"non-lowercase event names are never fired by a browser: {bad}"


def test_drawer_buttons_do_not_submit_and_form_submission_runs_action_once(report: dict) -> None:
    for label, form in report["forms"].items():
        assert form["types"] == ["button", "button"], label
        assert form["prevented"], label
        if label == "Download JSON":
            assert report["api_get_paths"].count("/api/svc/memory/export") == 1
        else:
            title = "Save new memory revision" if label == "Save revision" else label
            assert form["click_actions"] == form["submit_actions"] == [title], label


def test_fast_load_cancels_delayed_skeleton(report: dict) -> None:
    assert not report["late_skeleton"]


def test_unmount_invalidates_pending_memory_list(report: dict) -> None:
    assert not report["stale_render"]


def test_unreachable_memory_service_shows_error_state_and_no_rows() -> None:
    # Failure path: the tab must not throw or show a confident empty state when the API is down.
    result = _run("down")
    assert result["errors"] == [], result["errors"]
    checks = result["checks"]
    assert checks["row_count"] == 0, checks
    assert checks["error_shown"], checks

"""Regression test: V2.ui shared widgets must not shadow the module-level el() builder.

dashboard/v2/static/app.js defines `function el(tag, attrs)` — the DOM builder every
widget is written against — and five shared widgets (skeleton, empty, error, chips,
table) took their container as a parameter ALSO named `el`. Inside those functions every
`el("div", …)` call therefore tried to call the container element and threw
`TypeError: el is not a function`, so every empty/error/skeleton/table render crashed
and the stub tabs rendered blank.

The test runs the REAL app.js under node with a minimal fake DOM (the shim below is a
string; no browser, and none of the widget code is copied into the test) and calls
every affected widget — asserting each one renders without throwing and appends
children to the container it was handed.

Point V2_APPJS_UNDER_TEST at another app.js copy to test that file instead
(how the fix was verified to fail against the pre-fix code).

The same harness then boots the real shell: the fake shell DOM deliberately has no #sync-btn
(the header's "Sync skills" button was removed), so boot() must wire the remaining controls without
it. TestShellHasNoDiffTabOrSyncButton checks the shipped index.html / app.js / tabs directory no
longer reference the removed Diff tab assets or the sync button.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = Path(
    os.environ.get("V2_APPJS_UNDER_TEST")
    or (ROOT / "dashboard" / "v2" / "static" / "app.js")
)
INDEX_HTML = ROOT / "dashboard" / "v2" / "static" / "index.html"

# The fake DOM + scenario, executed by `node -e`. document.readyState stays "loading" so that loading
# app.js only registers its DOMContentLoaded listener; the scenario fires it later to boot the shell
# against the fake shell DOM. Errors are collected (uncaught timer exceptions included) into the JSON
# result instead of crashing, so pytest reports which step failed rather than "node died".
HARNESS_JS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");

const out = { ok: false, errors: [], checks: {} };
process.on("uncaughtException", (e) => {
  out.errors.push("uncaught: " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e)));
});

function makeText(text) { return { nodeType: 3, textContent: String(text) }; }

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
    setAttribute(k, v) { node.attrs[k] = String(v); if (k === "id") node.id = String(v); },
    getAttribute(k) { return k in node.attrs ? node.attrs[k] : null; },
    removeAttribute(k) { delete node.attrs[k]; },
    hasAttribute(k) { return k in node.attrs; },
    addEventListener(ev, fn) { (node._listeners = node._listeners || {})[ev] = fn; },
    removeEventListener() {},
    click() { if (node._listeners && node._listeners.click) node._listeners.click({ currentTarget: node, stopPropagation() {} }); },
    focus() {}, blur() {},
    closest() { return null; },
    contains() { return false; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    getBoundingClientRect() { return { left: 0, right: 0, top: 0, bottom: 0, width: 0, height: 0 }; },
    get textContent() { return node._text !== null && node._text !== undefined ? node._text : node.children.map((c) => c.textContent).join(""); },
    set textContent(v) {
      const old = node.children;
      node.children = [];
      node._text = String(v);
      for (const c of old) c.parent = null;
    },
  };
  const classes = new Set();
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
  return node;
}

const docListeners = {};
const winListeners = {};

const doc = {
  readyState: "loading", // keeps the shell's boot() from running; widgets only
  documentElement: makeEl("html"),
  body: makeEl("body"),
  activeElement: null,
  hidden: false,
  title: "",
  createElement: (t) => makeEl(t),
  createTextNode: makeText,
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  removeEventListener() {},
};

const win = {
  document: doc,
  localStorage: (() => {
    const m = {};
    return {
      getItem: (k) => (k in m ? m[k] : null),
      setItem: (k, v) => { m[k] = String(v); },
      removeItem: (k) => { delete m[k]; },
    };
  })(),
  location: { hash: "" },
  history: { pushState() {}, replaceState() {} },
  matchMedia: () => ({ matches: false, media: "", addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }),
  requestAnimationFrame: (cb) => setTimeout(() => cb(Date.now()), 0),
  addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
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
  out.errors.push("load: " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e)));
}

function walk(node, acc) {
  for (const c of node.children || []) { acc.push(c); walk(c, acc); }
  return acc;
}

// app.js's el() builder maps {class: …} onto className (not setAttribute), so read className.
const clsOf = (n) => String(n.className || (n.attrs && n.attrs.class) || "");

// Run each widget call in its own guard so one failure (as on the pre-fix code) still
// lets every other check execute.
function step(name, fn) {
  try { fn(); } catch (e) {
    out.errors.push(name + ": " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e)));
  }
}

async function scenario() {
  const V2 = globalThis.window.V2;
  out.checks.has_v2 = Boolean(V2 && V2.ui && typeof V2.ui.empty === "function");

  const name = "Boss: research & planning / long worker name";
  const nameNode = makeEl("button");
  step("fullName", () => {
    const returned = V2.ui.fullName(nameNode, name);
    out.checks.full_name = [returned === nameNode, nameNode.getAttribute("data-full-name"), nameNode.getAttribute("title")];
  });

  // V2.ui.empty
  const hostEmpty = makeEl("div");
  step("empty", () => {
    V2.ui.empty(hostEmpty, {
      title: "No running workers",
      body: "Workers appear here once the swarm starts.",
      actionLabel: "Open Swarm",
      onAction: () => {},
    });
  });
  out.checks.empty_children = hostEmpty.children.length;
  out.checks.empty_has_title = walk(hostEmpty, []).some((n) => String(n.textContent || "").includes("No running workers"));

  // V2.ui.error
  const hostError = makeEl("div");
  step("error", () => {
    V2.ui.error(hostError, { what: "Couldn't load worker cards", why: "upstream 502", onRetry: () => {} });
  });
  out.checks.error_children = hostError.children.length;
  out.checks.error_has_why = walk(hostError, []).some((n) => String(n.textContent || "") === "upstream 502");

  // V2.ui.skeleton — becomes visible after its 300 ms delay; real timers advanced by waiting
  const hostSk = makeEl("div");
  let sk = null;
  step("skeleton", () => { sk = V2.ui.skeleton(hostSk, 5, "table"); });
  if (sk) await new Promise((r) => setTimeout(r, 400));
  out.checks.skeleton_children = hostSk.children.length;
  out.checks.skeleton_aria_busy = hostSk.getAttribute("aria-busy");
  out.checks.skeleton_lines = walk(hostSk, []).filter((n) => clsOf(n) === "sk-line").length;
  if (sk) step("skeleton.cancel", () => sk.cancel());
  out.checks.skeleton_after_cancel_children = hostSk.children.length;
  out.checks.skeleton_after_cancel_busy = hostSk.getAttribute("aria-busy");

  // V2.ui.chips — zero filters (container cleared, stays empty) and three + Clear all
  const hostChips0 = makeEl("div");
  step("chips(empty)", () => { V2.ui.chips(hostChips0, [], () => {}); });
  out.checks.chips_empty_children = hostChips0.children.length;

  const removed = [];
  const hostChips = makeEl("div");
  step("chips(3)", () => {
    V2.ui.chips(hostChips,
      [{ key: "a", label: "A" }, { key: "b", label: "B" }, { key: "c", label: "C" }],
      (k) => removed.push(k), () => {});
  });
  out.checks.chips_children = hostChips.children.length;
  out.checks.chips_chip_count = walk(hostChips, []).filter((n) => clsOf(n) === "v2-chip").length;

  // V2.ui.table — 0 rows must render the empty state, never a blank panel
  const hostT0 = makeEl("div");
  hostT0.id = "t0";
  step("table(0 rows)", () => {
    V2.ui.table(hostT0, { columns: [{ key: "name", label: "Name" }], rows: [] });
  });
  out.checks.table_zero_children = hostT0.children.length;
  out.checks.table_zero_has_empty = walk(hostT0, []).some((n) => String(n.textContent || "").includes("No rows"));

  // V2.ui.table — 3 real rows: bar + wrap appended, header row + 3 body rows
  const hostT = makeEl("div");
  hostT.id = "t3";
  let handle = null;
  step("table(3 rows)", () => {
    handle = V2.ui.table(hostT, {
      name: "workers",
      columns: [
        { key: "name", label: "Name" },
        { key: "status", label: "Status" },
        { key: "cpu", label: "CPU", align: "num" },
      ],
      rows: [
        { id: 1, name: "alpha", status: "running", cpu: 11 },
        { id: 2, name: "beta", status: "idle", cpu: 3 },
        { id: 3, name: "gamma", status: "running", cpu: 27 },
      ],
    });
  });
  out.checks.table_rows_children = hostT.children.length;
  const wraps = hostT.children.filter((c) => clsOf(c) === "v2-table-wrap");
  out.checks.table_tr_count = wraps.length ? walk(wraps[0], []).filter((n) => n.tagName === "TR").length : 0;
  out.checks.table_td_labels = wraps.length ? walk(wraps[0], []).filter((n) => n.tagName === "TD").map((n) => n.attrs["data-label"]) : [];
  out.checks.table_update_ok = (() => {
    if (!handle) return false;
    try { handle.update({ rows: [{ id: 9, name: "x", status: "idle", cpu: 1 }] }); return true; }
    catch (e) { out.errors.push("table.update: " + String(e)); return false; }
  })();
  out.checks.table_destroy_children = (() => {
    if (!handle) return -1;
    try { handle.destroy(); return hostT.children.length; }
    catch (e) { out.errors.push("table.destroy: " + String(e)); return -1; }
  })();

  // Router isolation test: boot shell DOM, register tab A (unmount throws + poller) and tab B
  const shellIds = {};
  const ensureId = (id, tag) => {
    const n = makeEl(tag || "div");
    n.id = id;
    shellIds[id] = n;
    return n;
  };
  ensureId("page", "main");
  ensureId("page-actions", "div");
  ensureId("page-title", "h1");
  ensureId("page-purpose", "p");
  ensureId("page-search", "input");
  ensureId("live", "div");
  ensureId("nav", "nav");
  ensureId("theme-btn", "button");
  ensureId("menu-btn", "button");
  ensureId("sidebar", "aside");
  ensureId("swarm-chip", "span");
  ensureId("source-chip", "span");
  ensureId("loop-alert-slot", "div");
  ensureId("freshness", "span");
  ensureId("toasts", "div");
  ensureId("overlays", "div");

  doc.getElementById = (id) => shellIds[id] || null;

  let tabAPollTicks = 0;
  let tabBMounted = false;
  V2.register({
    id: "taba",
    title: "Tab A",
    group: "Now",
    purpose: "Tab A purpose",
    mount(root, ctx) {
      root.className = "t-taba";
      root.append(doc.createElement("div"));
      ctx.poll(() => { tabAPollTicks += 1; }, 20);
    },
    unmount() {
      throw new Error("taba unmount boom");
    },
  });
  V2.register({
    id: "tabb",
    title: "Tab B",
    group: "Work",
    purpose: "Tab B purpose",
    mount(root) {
      tabBMounted = true;
      const bDiv = doc.createElement("div");
      bDiv.textContent = "Tab B content";
      root.append(bDiv);
    },
  });
  let tabCMountCalls = 0;
  V2.register({
    id: "tabc",
    title: "Tab C",
    group: "Work",
    purpose: "Tab C purpose",
    mount(root) {
      tabCMountCalls += 1;
      if (tabCMountCalls === 1) throw new Error("tabc mount boom");
      const cDiv = doc.createElement("div");
      cDiv.textContent = "Tab C recovered";
      root.append(cDiv);
    },
  });

  // Boot the router on #/taba. shellIds deliberately has no "sync-btn" (the header's "Sync skills"
  // button is gone): boot() must wire the remaining shell controls without touching that element.
  win.location.hash = "#/taba";
  out.checks.shell_has_no_sync_btn = doc.getElementById("sync-btn") === null;
  const errorsBeforeBoot = out.errors.length;
  step("boot(taba)", () => {
    for (const fn of docListeners["DOMContentLoaded"] || []) fn();
  });
  out.checks.boot_without_sync_btn = out.errors.length === errorsBeforeBoot;
  step("full-name tooltip", () => {
    const tip = doc.body.children.find((node) => node.id === "v3-hover-tip");
    tip.getBoundingClientRect = () => ({ width: 200, height: 60 });
    nameNode.getBoundingClientRect = () => ({ left: 1240, top: 760, bottom: 790 });
    nameNode.closest = (selector) => selector === "[data-full-name]" ? nameNode : null;
    const dispatch = (type, props) => {
      for (const fn of docListeners[type] || []) fn({ target: nameNode, ...props });
    };
    out.checks.tip_initially_hidden = tip.hidden;
    dispatch("pointerover");
    out.checks.tip_hover = [tip.hidden, tip.textContent, nameNode.getAttribute("title"), tip.style.left, tip.style.top];
    dispatch("pointerout", { relatedTarget: nameNode });
    out.checks.tip_ignores_internal_move = !tip.hidden;
    dispatch("pointerout");
    out.checks.tip_pointerout = [tip.hidden, nameNode.getAttribute("title")];
    dispatch("focusin");
    out.checks.tip_focus = [tip.hidden, nameNode.getAttribute("aria-describedby")];
    dispatch("keydown", { key: "Escape" });
    out.checks.tip_escape = [tip.hidden, nameNode.getAttribute("title"), nameNode.getAttribute("aria-describedby")];
    dispatch("pointerover", { pointerType: "touch" });
    out.checks.tip_ignores_touch_hover = tip.hidden;
  });
  await new Promise((r) => setTimeout(r, 30));
  const ticksBeforeRouteChange = tabAPollTicks;

  // Route #/taba -> #/tabb (taba.unmount throws!)
  win.location.hash = "#/tabb";
  let routeErrorCaughtByCaller = false;
  try {
    for (const fn of winListeners["hashchange"] || []) fn();
  } catch (e) {
    routeErrorCaughtByCaller = true;
  }
  const ticksAtRouteChange = tabAPollTicks;
  await new Promise((r) => setTimeout(r, 60));
  const ticksAfterWait = tabAPollTicks;

  out.checks.route_unmount_threw = routeErrorCaughtByCaller;
  out.checks.route_tabb_mounted = tabBMounted;
  out.checks.route_h1_title = shellIds["page-title"].textContent;
  out.checks.route_doc_title = doc.title;
  out.checks.route_taba_poller_ran = ticksBeforeRouteChange >= 1;
  out.checks.route_taba_poller_stopped = ticksAfterWait === ticksAtRouteChange;

  // Route #/tabb -> #/tabc (tabc.mount throws on first attempt!)
  win.location.hash = "#/tabc";
  let mountErrorCaughtByCaller = false;
  try {
    for (const fn of winListeners["hashchange"] || []) fn();
  } catch (e) {
    mountErrorCaughtByCaller = true;
  }
  const nodesOnC = walk(shellIds["page"], []);
  const pageTextOnC = nodesOnC.map((n) => n.textContent || "").join(" ");
  out.checks.route_mount_threw = mountErrorCaughtByCaller;
  out.checks.route_tabc_error_shown = pageTextOnC.includes("Couldn't open Tab C") && pageTextOnC.includes("tabc mount boom");
  const retryBtn = nodesOnC.find((n) => n.tagName === "BUTTON" && n.textContent === "Retry");
  if (retryBtn) retryBtn.click();
  const pageTextAfterRetry = walk(shellIds["page"], []).map((n) => n.textContent || "").join(" ");
  out.checks.route_tabc_retry_recovered = pageTextAfterRetry.includes("Tab C recovered");

  // v3 workspace aliases: #/runs -> swarm, #/brain -> knowledge, #/models -> pool, #/now -> overview
  for (const [id, title] of [["swarm", "Swarm"], ["knowledge", "Knowledge"], ["pool", "Pool"], ["overview", "Overview"]]) {
    V2.register({ id, title, group: "Work", mount() {} });
  }
  out.checks.aliases = {};
  for (const alias of ["runs", "brain", "models", "now"]) {
    win.location.hash = "#/" + alias + "?q=x";
    step("alias " + alias, () => { for (const fn of winListeners["hashchange"] || []) fn(); });
    out.checks.aliases[alias] = shellIds["page-title"].textContent;
  }
  out.checks.version = V2.version;
}

function finish() {
  out.ok = out.errors.length === 0;
  // app.js keeps a module-level setInterval alive, so exit explicitly once stdout has
  // flushed (the callback matters: pipe writes are async in node).
  process.stdout.write(JSON.stringify(out, null, 2), () => process.exit(0));
}
scenario().then(finish).catch((e) => {
  out.errors.push("scenario: " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e)));
  finish();
});
"""


@unittest.skipUnless(shutil.which("node"), "node is not on PATH — cannot run the real app.js")
class TestV2WidgetsRender(unittest.TestCase):
    """Every V2.ui widget that takes a container must render into it without throwing."""

    @classmethod
    def setUpClass(cls) -> None:
        env = dict(os.environ, APPJS_PATH=str(APP_JS))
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

    def test_no_exceptions_from_any_widget(self) -> None:
        self.assertEqual(
            self.result["errors"], [],
            "widgets threw while rendering:\n" + "\n".join(self.result["errors"]),
        )

    def test_full_name_helper_and_tooltip(self) -> None:
        checks = self.result["checks"]
        name = "Boss: research & planning / long worker name"
        self.assertEqual(checks["full_name"], [True, name, name])
        self.assertTrue(checks["tip_initially_hidden"])
        self.assertEqual(checks["tip_hover"], [False, name, None, "1072px", "692px"])
        self.assertTrue(checks["tip_ignores_internal_move"])
        self.assertEqual(checks["tip_pointerout"], [True, name])
        self.assertEqual(checks["tip_focus"], [False, "v3-hover-tip"])
        self.assertEqual(checks["tip_escape"], [True, name, None])
        self.assertTrue(checks["tip_ignores_touch_hover"])

    def test_empty_renders_into_container(self) -> None:
        self.assertGreaterEqual(self.result["checks"]["empty_children"], 1)
        self.assertTrue(self.result["checks"]["empty_has_title"])

    def test_error_renders_into_container(self) -> None:
        self.assertGreaterEqual(self.result["checks"]["error_children"], 1)
        self.assertTrue(self.result["checks"]["error_has_why"])

    def test_skeleton_renders_after_delay_and_cancels_clean(self) -> None:
        checks = self.result["checks"]
        self.assertGreaterEqual(checks["skeleton_children"], 1, "skeleton never became visible")
        self.assertEqual(checks["skeleton_aria_busy"], "true")
        self.assertEqual(checks["skeleton_lines"], 5)
        self.assertEqual(checks["skeleton_after_cancel_children"], 0, "cancel() must remove the skeleton")
        self.assertIsNone(checks["skeleton_after_cancel_busy"])

    def test_chips_renders_zero_and_three_filters(self) -> None:
        checks = self.result["checks"]
        self.assertEqual(checks["chips_empty_children"], 0)
        self.assertEqual(checks["chips_children"], 4, "3 chips + the Clear all button")
        self.assertEqual(checks["chips_chip_count"], 3)

    def test_table_zero_rows_renders_empty_state(self) -> None:
        checks = self.result["checks"]
        self.assertGreaterEqual(checks["table_zero_children"], 1, "blank panel instead of an empty state")
        self.assertTrue(checks["table_zero_has_empty"])

    def test_table_three_rows_renders_and_updates(self) -> None:
        checks = self.result["checks"]
        self.assertEqual(checks["table_rows_children"], 2, "expected the table bar and the wrap")
        self.assertEqual(checks["table_tr_count"], 4, "1 header row + 3 body rows")
        self.assertEqual(checks["table_td_labels"], ["Name", "Status", "CPU"] * 3, "mobile card labels")
        self.assertTrue(checks["table_update_ok"])
        self.assertEqual(checks["table_destroy_children"], 0)

    def test_route_isolation_when_unmount_or_mount_throws(self) -> None:
        checks = self.result["checks"]
        self.assertFalse(checks["route_unmount_threw"], "unmount exception escaped onRouteChange()")
        self.assertTrue(checks["route_tabb_mounted"], "Tab B must mount even if Tab A's unmount threw")
        self.assertEqual(checks["route_h1_title"], "Tab B")
        self.assertEqual(checks["route_doc_title"], "Tab B · SantaWork")
        self.assertTrue(checks["route_taba_poller_ran"])
        self.assertTrue(checks["route_taba_poller_stopped"], "Tab A's pollers must be stopped when leaving Tab A")
        self.assertFalse(checks["route_mount_threw"], "mount exception escaped onRouteChange()")
        self.assertTrue(checks["route_tabc_error_shown"], "Tab C mount failure must render V2.ui.error")
        self.assertTrue(checks["route_tabc_retry_recovered"], "Retry button must re-run route and mount Tab C")

    def test_workspace_aliases_route_to_their_default_tab(self) -> None:
        self.assertEqual(self.result["checks"]["aliases"],
                         {"runs": "Swarm", "brain": "Knowledge", "models": "Pool", "now": "Overview"})
        self.assertEqual(self.result["checks"]["version"], "3.0")

    def test_boot_runs_without_sync_button(self) -> None:
        """The header's "Sync skills" button is gone: boot() must not need #sync-btn."""
        checks = self.result["checks"]
        self.assertTrue(checks["shell_has_no_sync_btn"], "the harness must boot the shell with no #sync-btn element")
        self.assertTrue(checks["boot_without_sync_btn"], "boot() threw with no #sync-btn in the DOM")


class TestShellHasNoDiffTabOrSyncButton(unittest.TestCase):
    """The v2 shell no longer ships the Diff tab or the "Sync skills" header button."""

    def test_index_html_has_no_diff_tab_assets_or_sync_button(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        for removed in ("sync-btn", "Sync skills", "tabs/diff.js", "tabs/diff.css"):
            self.assertNotIn(removed, html)
        # the theme picker that sat next to "Sync skills" stays
        self.assertIn('<button class="btn ghost" id="theme-btn" aria-label="Colour theme">', html)

    def test_diff_tab_files_are_deleted(self) -> None:
        for name in ("diff.js", "diff.css"):
            path = INDEX_HTML.parent / "tabs" / name
            self.assertFalse(path.exists(), f"{path.relative_to(ROOT)} should be deleted")

    def test_every_tab_asset_index_html_references_exists(self) -> None:
        """A deleted tab must take its <script>/<link> tags with it: no request may 404."""
        html = INDEX_HTML.read_text(encoding="utf-8")
        referenced = set(re.findall(r'(?:src|href)="(tabs/[^"]+)"', html))
        self.assertIn("tabs/pipelines.js", referenced)
        for rel in sorted(referenced):
            self.assertTrue((INDEX_HTML.parent / rel.split("?", 1)[0]).is_file(), f"index.html references missing {rel}")

    def test_app_js_has_no_sync_skills_handler(self) -> None:
        src = APP_JS.read_text(encoding="utf-8")
        for removed in ("syncSkills", "sync-btn", "/api/sync_skills"):
            self.assertNotIn(removed, src)

    def test_santawork_shell_survives_the_santaclaude_ui_sync(self) -> None:
        """UI syncs must keep SantaWork's brand + Proxy Pool tab and the OpenCode-default Jev (no Gemini key)."""
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn("<title>Overview · SantaWork</title>", html)
        self.assertIn('<span class="brand-name">SantaWork</span>', html)
        self.assertIn('id="mesh-node-chip"', html)
        for asset in ("tabs/proxies.js", "tabs/proxies.css", "tabs/settings.js", "tabs/pool.js"):
            self.assertIn(asset, html)
        static = INDEX_HTML.parent
        for rel in ("app.js", "index.html", "tabs/settings.js", "tabs/pool.js", "tabs/providers.js",
                    "tabs/mesh.js", "tabs/overview.js", "tabs/chat.js", "tabs/codeindex.js", "tabs/memory.js"):
            self.assertNotRegex((static / rel).read_text(encoding="utf-8"), r"(?i)santaclaude|sclaude|[\u0e00-\u0e7f]", rel)
        app = APP_JS.read_text(encoding="utf-8")
        self.assertIn('tabs: ["settings", "proxies"]', app)
        self.assertIn("messageHandlers?.santaworkClipboard", app)
        settings = (static / "tabs" / "settings.js").read_text(encoding="utf-8")
        for card in ("st-mod", "st-tunnel", "st-mesh-sync", "st-mods"):
            self.assertIn(f'id="{card}"', settings)
        self.assertRegex(settings, r'\["opencode", "OpenCode Free — jev-1\.13-free \(Default\)"\],\s*\["gemini", "Gemini Decision 2 — gemini-decision-2"\]')
        self.assertIn('v === (jev.provider || "opencode")', settings)
        self.assertNotRegex(settings, r'id="st-jev-key"[^>]*\svalue=')


if __name__ == "__main__":
    unittest.main()


"""Tests for dashboard/svc_pool_stats.py, GET /api/pools/stats, and Pool tab Usage section."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

_tmp_home = tempfile.TemporaryDirectory()

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "dashboard" / "server.py"
APP_JS = ROOT / "dashboard" / "v2" / "static" / "app.js"
POOL_JS = ROOT / "dashboard" / "v2" / "static" / "tabs" / "pool.js"

import sys
sys.path.insert(0, str(ROOT / "dashboard"))
import svc_pool_stats  # noqa: E402

with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_server_pool_stats", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)


def _make_line(
    *,
    v: int = 1,
    ts_start: float = 1000.0,
    ts_end: float = 1005.0,
    duration_ms: int = 5000,
    pipeline_id: str = "pipe_1",
    pipeline: str = "pipe-one",
    task_id: str = "t1",
    cwd: str | None = "/tmp",
    attempt: int = 1,
    pool: str = "fast",
    pick: str = "weighted",
    provider: str = "a",
    model: str = "glm-5.3-flash",
    effort: str | None = "low",
    outcome: str = "ok",
    exit_code: int | None = 0,
    reason: str | None = None,
    relay_to: str | None = None,
) -> str:
    return json.dumps({
        "v": v,
        "ts_start": ts_start,
        "ts_end": ts_end,
        "duration_ms": duration_ms,
        "pipeline_id": pipeline_id,
        "pipeline": pipeline,
        "task_id": task_id,
        "cwd": cwd,
        "attempt": attempt,
        "pool": pool,
        "pick": pick,
        "provider": provider,
        "model": model,
        "effort": effort,
        "outcome": outcome,
        "exit_code": exit_code,
        "reason": reason,
        "relay_to": relay_to,
    })


class PoolStatsUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "model-attempts.jsonl"
        self.now = 1_800_000_000.0

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_missing_file_returns_exists_false_and_zeroed_windows(self) -> None:
        res = svc_pool_stats.pool_stats(self.path, self.now)
        self.assertEqual(res["ledger"], {
            "path": str(self.path),
            "exists": False,
            "first_ts": None,
            "lines": 0,
            "skipped_lines": 0,
        })
        self.assertEqual(res["windows"]["24h"], {
            "since": self.now - 86400.0,
            "attempts": 0,
            "errors": 0,
            "models": [],
        })
        self.assertEqual(res["windows"]["7d"], {
            "since": self.now - 7 * 86400.0,
            "attempts": 0,
            "errors": 0,
            "models": [],
        })

    def test_window_boundaries_25h_in_7d_not_24h_and_8d_in_neither(self) -> None:
        lines = [
            _make_line(ts_start=self.now - 3600, model="recent-m", duration_ms=1000),            # 1h old -> 24h & 7d
            _make_line(ts_start=self.now - 25 * 3600, model="day-plus-m", duration_ms=2000),     # 25h old -> 7d only
            _make_line(ts_start=self.now - 8 * 86400, model="ancient-m", duration_ms=3000),      # 8d old -> neither
        ]
        self.path.write_text("\n".join(lines) + "\n")
        res = svc_pool_stats.pool_stats(self.path, self.now)
        self.assertTrue(res["ledger"]["exists"])
        self.assertEqual(res["ledger"]["first_ts"], self.now - 8 * 86400)
        self.assertEqual(res["ledger"]["lines"], 3)
        self.assertEqual(res["ledger"]["skipped_lines"], 0)

        w24 = res["windows"]["24h"]
        w7d = res["windows"]["7d"]
        self.assertEqual(w24["attempts"], 1)
        self.assertEqual([m["model"] for m in w24["models"]], ["recent-m"])
        self.assertEqual(w7d["attempts"], 2)
        self.assertEqual({m["model"] for m in w7d["models"]}, {"recent-m", "day-plus-m"})

    def test_picks_outcomes_error_rate_last_error_and_sorting(self) -> None:
        t0 = self.now - 5000
        lines = [
            # fast / a / m1: 3 attempts (weighted ok, pinned marker_confirmed, relay stalled)
            _make_line(ts_start=t0 + 10, pool="fast", provider="a", model="m1", pick="weighted", outcome="ok", duration_ms=1000),
            _make_line(ts_start=t0 + 20, pool="fast", provider="a", model="m1", pick="pinned", outcome="marker_confirmed", duration_ms=2000),
            _make_line(ts_start=t0 + 30, pool="fast", provider="a", model="m1", pick="relay", outcome="stalled", reason="worker timed out", duration_ms=3000),
            # fast / agy / m0: 3 attempts (all weighted, 2 errors: older auth, newer exit)
            _make_line(ts_start=t0 + 15, pool="fast", provider="agy", model="m0", pick="weighted", outcome="auth", reason="token expired", duration_ms=500),
            _make_line(ts_start=t0 + 40, pool="fast", provider="agy", model="m0", pick="cli_cap", outcome="exit", reason="exit 137 OOM", duration_ms=1500),
            _make_line(ts_start=t0 + 25, pool="fast", provider="agy", model="m0", pick="weighted", outcome="marker_unconfirmed", reason="missing job done", duration_ms=1000),
            # normal / muse / spark: 1 attempt (historical normal line still readable)
            _make_line(ts_start=t0 + 50, pool="normal", provider="muse", model="spark", pick="weighted", outcome="ok", duration_ms=4000),
            # pinned / a / opus: 1 attempt
            _make_line(ts_start=t0 + 60, pool="pinned", provider="a", model="opus", pick="pinned", outcome="ok", duration_ms=3000),
        ]
        self.path.write_text("\n".join(lines) + "\n")
        res = svc_pool_stats.pool_stats(self.path, self.now)
        w24 = res["windows"]["24h"]
        self.assertEqual(w24["attempts"], 8)
        self.assertEqual(w24["errors"], 4)

        # Sorted by pool ("fast", "normal", "pinned"), then attempts desc, then model ("m0" before "m1" on tie)
        self.assertEqual(
            [(m["pool"], m["provider"], m["model"]) for m in w24["models"]],
            [("fast", "agy", "m0"), ("fast", "a", "m1"), ("normal", "muse", "spark"), ("pinned", "a", "opus")],
        )

        m0 = w24["models"][0]
        self.assertEqual(m0["attempts"], 3)
        self.assertEqual(m0["weighted"], 2)
        self.assertEqual(m0["cli_cap"], 1)
        self.assertEqual(m0["ok"], 0)
        self.assertEqual(m0["errors"], 3)
        self.assertAlmostEqual(m0["error_rate"], 1.0)
        self.assertEqual(m0["avg_duration_ms"], 1000)
        self.assertEqual(m0["by_outcome"], {"auth": 1, "exit": 1, "marker_unconfirmed": 1})
        self.assertEqual(m0["last_error"], {"ts": t0 + 40, "outcome": "exit", "reason": "exit 137 OOM"})

        m1 = w24["models"][1]
        self.assertEqual(m1["attempts"], 3)
        self.assertEqual(m1["weighted"], 1)
        self.assertEqual(m1["pinned"], 1)
        self.assertEqual(m1["relay"], 1)
        self.assertEqual(m1["cli_cap"], 0)
        self.assertEqual(m1["ok"], 2)
        self.assertEqual(m1["errors"], 1)
        self.assertAlmostEqual(m1["error_rate"], 1.0 / 3.0)
        self.assertEqual(m1["avg_duration_ms"], 2000)
        self.assertEqual(m1["by_outcome"], {"ok": 1, "marker_confirmed": 1, "stalled": 1})
        self.assertEqual(m1["last_error"], {"ts": t0 + 30, "outcome": "stalled", "reason": "worker timed out"})

        spark = w24["models"][2]
        self.assertIsNone(spark["last_error"])
        self.assertEqual(spark["error_rate"], 0.0)

    def test_aborted_is_valid_but_neither_success_nor_model_error(self) -> None:
        self.path.write_text(_make_line(
            ts_start=self.now - 10, outcome="aborted",
            reason="runner shutdown: SIGTERM at 2026-11-11T00:00:00.000Z",
        ) + "\n")
        res = svc_pool_stats.pool_stats(self.path, self.now)
        self.assertEqual(res["ledger"]["lines"], 1)
        self.assertEqual(res["ledger"]["skipped_lines"], 0)
        for window in res["windows"].values():
            self.assertEqual(window["attempts"], 1)
            self.assertEqual(window["errors"], 0)
            model = window["models"][0]
            self.assertEqual(model["ok"], 0)
            self.assertEqual(model["errors"], 0)
            self.assertEqual(model["error_rate"], 0)
            self.assertIsNone(model["last_error"])
            self.assertEqual(model["by_outcome"], {"aborted": 1})

    def test_malformed_and_v2_lines_skipped_and_counted(self) -> None:
        raw = "\n".join([
            "not valid json {{{",
            json.dumps({"v": 2, "ts_start": self.now - 10, "pool": "fast", "provider": "a", "model": "x", "pick": "weighted", "outcome": "ok", "duration_ms": 100}),
            json.dumps(["a", "list", "not", "dict"]),
            _make_line(ts_start=self.now - 60, model="good-m"),
        ]) + "\n"
        self.path.write_text(raw)
        res = svc_pool_stats.pool_stats(self.path, self.now)
        self.assertEqual(res["ledger"]["lines"], 1)
        self.assertEqual(res["ledger"]["skipped_lines"], 3)
        self.assertEqual(res["windows"]["24h"]["attempts"], 1)

    def test_swarm_native_and_custom_providers_counted_invalid_skipped(self) -> None:
        long_slug = "p" + "x" * 39  # 40-char max slug allowed by provider_gateway.SLUG
        self.path.write_text("\n".join([
            _make_line(ts_start=self.now - 10, provider="claude", model="sonnet"),
            _make_line(ts_start=self.now - 20, provider="codex", model="gpt-5.4"),
            _make_line(ts_start=self.now - 30, provider="agy", model="gemini-4-argon"),
            _make_line(ts_start=self.now - 40, provider="muse", model="muse-wonder-1.0"),
            _make_line(ts_start=self.now - 50, provider="my-pool_2", model="custom-m"),
            _make_line(ts_start=self.now - 55, provider=long_slug, model="custom-40"),
            _make_line(ts_start=self.now - 60, provider="", model="no-provider"),
            _make_line(ts_start=self.now - 70, provider="Bad Provider!", model="bad-id"),
            _make_line(ts_start=self.now - 80, provider="UPPER", model="bad-case"),
        ]) + "\n")
        res = svc_pool_stats.pool_stats(self.path, self.now)
        self.assertEqual(res["ledger"]["lines"], 6)
        self.assertEqual(res["ledger"]["skipped_lines"], 3)
        got = {(m["provider"], m["model"]) for m in res["windows"]["24h"]["models"]}
        self.assertEqual(got, {
            ("claude", "sonnet"), ("codex", "gpt-5.4"), ("agy", "gemini-4-argon"),
            ("muse", "muse-wonder-1.0"), ("my-pool_2", "custom-m"), (long_slug, "custom-40"),
        })

    def test_cache_skips_reparse_when_mtime_and_size_unchanged(self) -> None:
        self.path.write_text(_make_line(ts_start=self.now - 100, model="cached-m") + "\n")
        with mock.patch.object(svc_pool_stats, "_parse_ledger", wraps=svc_pool_stats._parse_ledger) as spy:
            r1 = svc_pool_stats.pool_stats(self.path, self.now)
            r2 = svc_pool_stats.pool_stats(self.path, self.now + 10)
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(r1["windows"]["24h"]["attempts"], 1)
            self.assertEqual(r2["windows"]["24h"]["attempts"], 1)
            self.assertEqual(r2["windows"]["24h"]["since"], self.now + 10 - 86400.0)

            # Append a line -> size/mtime changes -> re-parses
            with self.path.open("a") as f:
                f.write(_make_line(ts_start=self.now - 50, model="cached-m") + "\n")
            r3 = svc_pool_stats.pool_stats(self.path, self.now + 20)
            self.assertEqual(spy.call_count, 2)
            self.assertEqual(r3["windows"]["24h"]["attempts"], 2)


class PoolStatsRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = srv._ThreadedServer(("127.0.0.1", 0), srv.SantaDashboardHandler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self) -> None:
        self.home_patcher = mock.patch.object(Path, "home", return_value=Path(_tmp_home.name))
        self.home_patcher.start()
        self.ledger = Path(_tmp_home.name) / ".santawork" / "model-attempts.jsonl"
        self.ledger.parent.mkdir(parents=True, exist_ok=True)
        self.ledger.unlink(missing_ok=True)

    def tearDown(self) -> None:
        self.ledger.unlink(missing_ok=True)
        self.home_patcher.stop()

    def get_stats(self) -> tuple[int, dict]:
        with urllib.request.urlopen(self.base + "/api/pools/stats", timeout=10) as r:
            return r.status, json.loads(r.read())

    def test_route_returns_200_when_ledger_missing_and_when_populated(self) -> None:
        status, data = self.get_stats()
        self.assertEqual(status, 200)
        self.assertFalse(data["ledger"]["exists"])
        self.assertEqual(data["windows"]["24h"]["models"], [])

        now = srv.time.time()
        self.ledger.write_text(_make_line(ts_start=now - 120, model="glm-5.3-flash", outcome="ok") + "\n")
        status2, data2 = self.get_stats()
        self.assertEqual(status2, 200)
        self.assertTrue(data2["ledger"]["exists"])
        self.assertEqual(data2["windows"]["24h"]["attempts"], 1)
        self.assertEqual(data2["windows"]["24h"]["models"][0]["model"], "glm-5.3-flash")


HARNESS_POOL_JS = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");

const out = { ok: false, errors: [], checks: {} };
process.on("uncaughtException", (e) => {
  out.errors.push("uncaught: " + (e && e.stack ? e.stack.split("\n").slice(0, 4).join(" | ") : String(e)));
});

function makeText(text) { return { nodeType: 3, textContent: String(text) }; }

const doc = { readyState: "loading", title: "", activeElement: null, hidden: false };

function walk(node) {
  const acc = [];
  const rec = (n) => { for (const c of (n && n.children) || []) { acc.push(c); rec(c); } };
  rec(node);
  return acc;
}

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
    value: /^(INPUT|TEXTAREA|SELECT|OPTION)$/.test(String(tag || "div").toUpperCase()) ? "" : undefined,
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
    setAttribute(k, v) {
      node.attrs[k] = String(v);
      if (k === "id") node.id = String(v);
      if (k === "title") node.title = String(v);
      if (k === "value") node.value = String(v);
      if (k.startsWith("data-")) {
        const camel = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        node.dataset[camel] = String(v);
      }
    },
    getAttribute(k) { return k in node.attrs ? node.attrs[k] : null; },
    removeAttribute(k) { delete node.attrs[k]; },
    hasAttribute(k) { return k in node.attrs; },
    addEventListener(ev, fn) { (node._listeners = node._listeners || {})[ev] = fn; },
    removeEventListener() {},
    click() { if (node._listeners && node._listeners.click) node._listeners.click({ currentTarget: node, target: node, stopPropagation() {}, preventDefault() {} }); },
    focus() { doc.activeElement = node; },
    blur() { if (doc.activeElement === node) doc.activeElement = null; },
    closest() { return null; },
    querySelector(sel) { return node.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      return walk(node).filter((c) => {
        if (c.nodeType !== 1) return false;
        if (sel.startsWith(".")) return c.classList && c.classList.contains(sel.slice(1));
        if (sel === "tr") return c.tagName === "TR";
        if (sel === "tbody tr") return c.tagName === "TR" && c.parent && c.parent.tagName === "TBODY";
        return false;
      });
    },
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
const pageSearch = { value: "", listeners: {}, addEventListener(ev, fn) { this.listeners[ev] = fn; }, removeEventListener() {}, dispatchEvent() { if (this.listeners.input) this.listeners.input(); } };
doc.getElementById = (id) => id === "page-search" ? pageSearch : null;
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
  location: { hash: "#/pool" },
  history: { pushState() {}, replaceState() {} },
  matchMedia: () => ({ matches: false, media: "", addEventListener() {}, removeEventListener() {} }),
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

vm.runInThisContext(fs.readFileSync(process.env.APPJS_PATH, "utf8"), { filename: process.env.APPJS_PATH });
globalThis.V2 = globalThis.window.V2;

let registered = null;
V2.register = (spec) => { registered = spec; };
V2.ui.menu = (_anchor, items) => {
  const addFast = items.find((item) => item.label === "Add to fast");
  if (addFast) addFast.onSelect();
};

let statsFixture = {
  ledger: { path: "/Users/test/.santawork/model-attempts.jsonl", exists: false, first_ts: null, lines: 0, skipped_lines: 0 },
  windows: {
    "24h": { since: 1700000000, attempts: 0, errors: 0, models: [] },
    "7d": { since: 1699400000, attempts: 0, errors: 0, models: [] },
  },
};

const catalogFixture = {
  swarm: [
    { id: "glm/glm-5.3-flash", provider: "glm", pool_provider: "a", subgroup: "glm", model: "glm-5.3-flash", usable: true },
    { id: "vercel/xai/grok-4.7", provider: "vercel", pool_provider: "a", subgroup: "vercel", model: "vercel/xai/grok-4.7", usable: true },
    { id: "xai/grok-4.7-mini", provider: "xai", pool_provider: "a", subgroup: "xai", model: "grok-4.7-mini", usable: true },
    { id: "mmg/some-model", provider: "mmg", pool_provider: "a", subgroup: "mmg", model: "some-model", usable: true },
    { id: "plain-model", provider: "", pool_provider: "a", subgroup: "", model: "plain-model", usable: true },
  ],
  claude: [], clis: [],
};

V2.api.get = async (path) => {
  if (path === "/api/pools/config") {
    return {
      fast: [{ provider: "a", model: "grok-4.7" }],
      fast_effort: "low",
      enabled: ["fast", "pinned"],
      pinned: {
        jev: false, default_job: null, default_boss: null,
        cards: [{ title: "general", names: [{ name: "general" }], models: [{ provider: "a", model: "glm-5.3-flash" }] }],
      },
      hash: "h1", history: [],
    };
  }
  if (path === "/api/models/catalog") {
    return JSON.parse(JSON.stringify(catalogFixture));
  }
  if (path === "/api/status") {
    return { pools: [] };
  }
  if (path === "/api/pools/stats") {
    return JSON.parse(JSON.stringify(statsFixture));
  }
  throw new Error("unexpected path: " + path);
};

async function scenario() {
  vm.runInThisContext(fs.readFileSync(process.env.POOLJS_PATH, "utf8"), { filename: process.env.POOLJS_PATH });
  out.checks.registered = Boolean(registered && registered.id === "pool");

  const polls = [];
  const params = {};
  const ctx = {
    params,
    actions: makeEl("div"),
    setParams(patch) { Object.assign(params, patch); },
    setFreshness() {},
    poll(fn, ms) { polls.push({ fn, ms }); },
    toast() {},
    announce() {},
    confirm: async () => true,
  };

  // 1) Mount with missing ledger
  const root1 = makeEl("div");
  registered.mount(root1, ctx);
  await new Promise((r) => setTimeout(r, 30));

  const text1 = root1.textContent;
  out.checks.missing_ledger_msg = text1.includes("No attempts recorded yet. The runner starts writing ~/.santawork/model-attempts.jsonl from the next swarm run.");
  out.checks.has_usage_heading = text1.includes("Usage");
  const catalogHeadings = () => walk(root1).filter((n) => n.classList && n.classList.contains("t-pool-cat-group"));
  const subgroupHeadings = () => walk(root1).filter((n) => n.classList && n.classList.contains("t-pool-cat-subgroup"));
  let headings = catalogHeadings().map((n) => n.textContent);
  let subheadings = subgroupHeadings().map((n) => n.textContent);
  out.checks.gateway_catalog_headings = headings;
  out.checks.gateway_catalog_subheadings = subheadings;
  out.checks.gateway_catalog_heading_structure = headings.filter((t) => t.startsWith("a · ")).length === 1
    && headings.filter((t) => t === "a · 4").length === 1
    && headings.includes("In a pool · 2")
    && JSON.stringify(subheadings) === JSON.stringify(["direct · 1", "mmg · 1", "vercel · 1", "xai · 1"]);
  const pooledHeading = catalogHeadings().find((n) => n.textContent === "In a pool · 2");
  const glmRow = walk(root1).find((n) => n.classList && n.classList.contains("t-pool-cat-item") && n.title.startsWith("glm/glm-5.3-flash"));
  const glmName = glmRow && walk(glmRow).find((n) => n.classList && n.classList.contains("t-pool-cat-name"));
  out.checks.glm_model_under_subgroup = Boolean(pooledHeading && glmRow && glmRow.parent === pooledHeading.parent
    && glmName && glmName.textContent === "glm-5.3-flash" && glmRow.title.includes("glm/glm-5.3-flash"));
  out.checks.gateway_catalog_accessible = Boolean(walk(root1).find((n) => n.classList && n.classList.contains("t-pool-cat-provider") && n.attrs.role === "group" && n.attrs["aria-label"] === "a · 4")
    && walk(root1).some((n) => n.classList && n.classList.contains("t-pool-cat-subgroup-wrap") && n.attrs.role === "group" && n.attrs["aria-label"] === "direct · 1"));
  const addButton = walk(root1).find((n) => n.tagName === "BUTTON" && n.textContent === "Add" && n.attrs["aria-label"] === "Add glm-5.3-flash to a pool");
  out.checks.gateway_catalog_add_stores_a = Boolean(addButton);
  if (addButton) {
    addButton.click();
    const added = walk(root1).find((n) => n.classList && n.classList.contains("t-pool-name") && n.title === "drag to reorder · a/glm-5.3-flash");
    out.checks.gateway_catalog_added_entry = added ? { provider: added.title.split(" · ")[1].split("/")[0], model: added.textContent } : null;
  }
  pageSearch.value = "glm";
  pageSearch.dispatchEvent(new Event("input"));
  headings = catalogHeadings().map((n) => n.textContent);
  subheadings = subgroupHeadings().map((n) => n.textContent);
  out.checks.gateway_catalog_filtered_headings = headings;
  out.checks.gateway_catalog_filtered_subheadings = subheadings;
  out.checks.gateway_catalog_filter = JSON.stringify(headings) === JSON.stringify(["In a pool · 1"])
    && !headings.includes("a · 4")
    && subheadings.length === 0;
  pageSearch.value = "";
  pageSearch.dispatchEvent(new Event("input"));
  registered.unmount();

  // 2) Mount with populated ledger
  statsFixture = {
    ledger: { path: "/Users/test/.santawork/model-attempts.jsonl", exists: true, first_ts: 1700000100, lines: 5, skipped_lines: 1 },
    windows: {
      "24h": {
        since: 1700000000,
        attempts: 5,
        errors: 2,
        models: [
          {
            pool: "fast",
            provider: "a",
            model: "glm-5.3-flash",
            attempts: 5,
            weighted: 3,
            pinned: 1,
            relay: 1,
            cli_cap: 0,
            ok: 3,
            errors: 2,
            by_outcome: { ok: 3, stalled: 2 },
            error_rate: 0.4,
            avg_duration_ms: 4200,
            last_error: { ts: 1700000500, outcome: "stalled", reason: "worker timed out after 300s waiting for output" },
          },
        ],
      },
      "7d": {
        since: 1699400000,
        attempts: 0,
        errors: 0,
        models: [],
      },
    },
  };

  const polls2 = [];
  const ctx2 = {
    params: {},
    actions: makeEl("div"),
    setParams(patch) { Object.assign(ctx2.params, patch); },
    setFreshness() {},
    poll(fn, ms) { polls2.push({ fn, ms }); },
    toast() {},
    announce() {},
    confirm: async () => true,
  };
  const root2 = makeEl("div");
  registered.mount(root2, ctx2);
  await new Promise((r) => setTimeout(r, 30));

  const text2 = root2.textContent;
  out.checks.recorded_since_shown = text2.includes("Recorded since ");
  out.checks.populated_row_model = text2.includes("a/glm-5.3-flash");
  out.checks.populated_row_error_rate = text2.includes("40%");
  out.checks.populated_row_last_error = text2.includes("stalled") && text2.includes("worker timed out");
  out.checks.stats_poll_interval_ok = polls2.some((p) => p.ms >= 15000);

  // Toggle to 7d (which is empty in fixture) -> checks empty window state & URL param / storage
  const btn7d = walk(root2).find((n) => n.tagName === "BUTTON" && n.textContent.includes("7 d"));
  out.checks.has_7d_toggle = Boolean(btn7d);
  if (btn7d) {
    btn7d.click();
    const textAfter7d = root2.textContent;
    out.checks.window_param_updated = ctx2.params.window === "7d" || ctx2.params.usage === "7d";
    out.checks.empty_window_shown = textAfter7d.includes("Recorded since ") && (textAfter7d.includes("No attempts in the last 7") || textAfter7d.includes("0 attempts"));
  }
  registered.unmount();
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


@unittest.skipUnless(shutil.which("node"), "node is not on PATH")
class TestV2PoolUsageRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        env = dict(os.environ, APPJS_PATH=str(APP_JS), POOLJS_PATH=str(POOL_JS))
        proc = subprocess.run(
            ["node", "-e", HARNESS_POOL_JS],
            capture_output=True, text=True, env=env, timeout=30,
        )
        try:
            cls.result = json.loads(proc.stdout)
        except json.JSONDecodeError:
            cls.fail(f"node harness produced no JSON (exit {proc.returncode})\n{proc.stderr}\n{proc.stdout}")

    def test_no_js_errors(self) -> None:
        self.assertEqual(self.result["errors"], [])

    def test_empty_ledger_and_populated_row_render(self) -> None:
        c = self.result["checks"]
        self.assertTrue(c.get("has_usage_heading"), f"missing Usage heading: {c}")
        self.assertTrue(c.get("missing_ledger_msg"), f"missing ledger message: {c}")
        self.assertTrue(c.get("gateway_catalog_heading_structure"), f"wrong gateway catalog heading hierarchy: {c}")
        self.assertTrue(c.get("glm_model_under_subgroup"), f"glm model is not nested under its subgroup: {c}")
        self.assertTrue(c.get("gateway_catalog_accessible"), f"gateway hierarchy is not exposed to assistive tech: {c}")
        self.assertEqual(c.get("gateway_catalog_added_entry"), {"provider": "a", "model": "glm-5.3-flash"}, f"gateway add stored wrong pool entry: {c}")
        self.assertTrue(c.get("gateway_catalog_filter"), f"page filter did not hide non-matching catalog groups: {c}")
        self.assertTrue(c.get("gateway_catalog_add_stores_a"), f"gateway catalog add did not store provider a: {c}")
        self.assertTrue(c.get("recorded_since_shown"), f"missing Recorded since caption: {c}")
        self.assertTrue(c.get("populated_row_model"), f"missing model in row: {c}")
        self.assertTrue(c.get("populated_row_error_rate"), f"missing error rate in row: {c}")
        self.assertTrue(c.get("populated_row_last_error"), f"missing last error in row: {c}")
        self.assertTrue(c.get("stats_poll_interval_ok"), f"stats poll must be >= 15s: {c}")
        self.assertTrue(c.get("has_7d_toggle"), f"missing 7 d toggle button: {c}")
        self.assertTrue(c.get("window_param_updated"), f"7 d toggle did not update URL param: {c}")
        self.assertTrue(c.get("empty_window_shown"), f"empty window state did not render: {c}")


if __name__ == "__main__":
    unittest.main()

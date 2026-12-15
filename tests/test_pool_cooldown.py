"""Tests for usage-limit cooldowns on the Pool tab: read_cooldowns, the
"cooldowns" key of GET /api/pools/config and POST /api/pools/cooldown/release
in dashboard/server.py, plus the benched-row render in pool.js.

Modelled on tests/test_pool_stats.py: server.py is loaded against a temp HOME
and the real HTTP routes run on a threaded server; the JS render uses the same
node DOM-shim harness style (app.js + pool.js in a vm)."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

_tmp_home = tempfile.TemporaryDirectory()

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "dashboard" / "server.py"
APP_JS = ROOT / "dashboard" / "v2" / "static" / "app.js"
POOL_JS = ROOT / "dashboard" / "v2" / "static" / "tabs" / "pool.js"

with mock.patch.dict(os.environ, {"HOME": _tmp_home.name}):
    spec = importlib.util.spec_from_file_location("dashboard_server_pool_cooldown", SERVER)
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)

NOW = 1_800_000_000.0


def _cooldown(until: float, *, since: float = NOW - 600.0,
              reason: str = "5-hour usage limit reached",
              pipeline_id: str | None = "pipe_1",
              task_id: str | None = "t1") -> dict:
    return {"until": until, "since": since, "reason": reason,
            "pipeline_id": pipeline_id, "task_id": task_id}


def _file(models: dict) -> dict:
    return {"v": 1, "models": models}


class ReadCooldownsTests(unittest.TestCase):
    """read_cooldowns(now) — active entries only, tolerant of a missing/corrupt file."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "model-cooldowns.json"
        patcher = mock.patch.object(srv, "COOLDOWNS_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write(self, payload) -> None:
        self.path.write_text(payload if isinstance(payload, str) else json.dumps(payload),
                             encoding="utf-8")

    def test_active_kept_expired_and_boundary_dropped_with_fields(self) -> None:
        self._write(_file({
            "a/glm-5.3-flash": _cooldown(NOW + 900),
            "a/gpt-6-sol[1m]": _cooldown(NOW - 3600, reason="already reset"),
            "agy/gemini-4-argon-low": _cooldown(NOW),  # until <= now is expired
        }))
        res = srv.read_cooldowns(NOW)
        self.assertEqual(list(res), ["a/glm-5.3-flash"])
        entry = res["a/glm-5.3-flash"]
        self.assertEqual(entry["until"], NOW + 900)
        self.assertEqual(entry["since"], NOW - 600)
        self.assertEqual(entry["reason"], "5-hour usage limit reached")
        self.assertEqual(entry["pipeline_id"], "pipe_1")
        self.assertEqual(entry["task_id"], "t1")
        self.assertEqual(entry["remaining_s"], 900)
        # remaining_s tracks the `now` argument, not wall-clock
        self.assertEqual(srv.read_cooldowns(NOW + 300)["a/glm-5.3-flash"]["remaining_s"], 600)

    def test_missing_file_is_empty_not_an_error(self) -> None:
        self.assertEqual(srv.read_cooldowns(NOW), {})

    def test_corrupt_json_is_empty(self) -> None:
        self._write("{not json {{{")
        self.assertEqual(srv.read_cooldowns(NOW), {})

    def test_wrong_shapes_are_empty(self) -> None:
        for payload in ({"v": 1}, {"v": 1, "models": []}, {"v": 1, "models": {"a/x": "nope"}},
                        {"v": 1, "models": {"a/x": {"since": 1}}}):  # until missing/invalid
            with self.subTest(payload=payload):
                self._write(payload)
                self.assertEqual(srv.read_cooldowns(NOW), {})


class CooldownRouteTests(unittest.TestCase):
    """The real HTTP routes: GET /api/pools/config and POST /api/pools/cooldown/release."""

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
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cd = Path(self.tmp.name) / "model-cooldowns.json"
        self.hist = Path(self.tmp.name) / "pool-changes.jsonl"
        for name, value in (("COOLDOWNS_PATH", self.cd), ("POOL_HISTORY_PATH", self.hist)):
            patcher = mock.patch.object(srv, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def get_config(self) -> tuple[int, dict]:
        with urllib.request.urlopen(self.base + "/api/pools/config", timeout=10) as r:
            return r.status, json.loads(r.read())

    def post(self, path: str, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                raw = r.read()
                return r.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, json.loads(raw) if raw else {}

    def test_get_config_cooldowns_key_and_hash_ignores_cooldown_file(self) -> None:
        status, before = self.get_config()
        self.assertEqual(status, 200)
        self.assertEqual(before.get("cooldowns"), {})  # missing file -> {} and 200
        expected_hash = srv._cfg_hash(srv.CONFIG_PATH.read_bytes())
        self.assertEqual(before["hash"], expected_hash)

        self.cd.write_text(json.dumps(_file({"a/glm-5.3-flash": _cooldown(srv.time.time() + 900)})),
                           encoding="utf-8")
        status2, after = self.get_config()
        self.assertEqual(status2, 200)
        self.assertIn("a/glm-5.3-flash", after["cooldowns"])
        self.assertGreater(after["cooldowns"]["a/glm-5.3-flash"]["remaining_s"], 0)
        # cooldowns live outside config/santaclaude.json: they must NOT bump hash
        # (pool.js's save/conflict logic hashes config bytes only)
        self.assertEqual(after["hash"], before["hash"])
        self.assertEqual(after["hash"], expected_hash)
        for key in ("fast", "fast_effort", "pinned", "history", "defaults_available"):
            self.assertIn(key, after)
        self.assertNotIn("normal", after)

    def test_get_config_corrupt_cooldown_file_still_200_empty(self) -> None:
        self.cd.write_text("{not json {{{", encoding="utf-8")
        status, data = self.get_config()
        self.assertEqual(status, 200)
        self.assertEqual(data["cooldowns"], {})

    def test_release_removes_key_rewrites_atomically_and_logs_history(self) -> None:
        self.cd.write_text(json.dumps(_file({
            "a/glm-5.3-flash": _cooldown(srv.time.time() + 900),
            "agy/gemini-4-argon-low": _cooldown(srv.time.time() + 1800),
        })), encoding="utf-8")
        status, data = self.post("/api/pools/cooldown/release", {"model": "a/glm-5.3-flash"})
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "ok")
        self.assertNotIn("a/glm-5.3-flash", data["cooldowns"])
        self.assertIn("agy/gemini-4-argon-low", data["cooldowns"])

        on_disk = json.loads(self.cd.read_text(encoding="utf-8"))
        self.assertEqual(list(on_disk["models"]), ["agy/gemini-4-argon-low"])
        # atomic write: the .tmp was renamed away, never left behind as a partial file
        self.assertEqual(list(Path(self.tmp.name).glob("*.tmp")), [])

        lines = self.hist.read_text(encoding="utf-8").splitlines()
        rec = json.loads(lines[-1])
        self.assertEqual(rec["action"], "cooldown-release")
        self.assertTrue(rec["changes"][0].startswith("a/glm-5.3-flash released (was until "),
                        rec["changes"])
        self.assertIsInstance(rec["ts"], float)

    def test_release_agy_variant_removes_base_and_all_effort_siblings(self) -> None:
        base = "agy/claude-opus-5-5"
        opus_keys = [base] + [f"{base}-{effort}" for effort in
                              ("minimal", "low", "medium", "high", "xhigh", "max")]
        models = {key: _cooldown(srv.time.time() + 3600) for key in opus_keys}
        models["agy/gemini-4-argon-low"] = _cooldown(srv.time.time() + 3600)
        models["a/claude-opus-5-5-high"] = _cooldown(srv.time.time() + 3600)
        self.cd.write_text(json.dumps(_file(models)), encoding="utf-8")
        before_lines = self.hist.read_text(encoding="utf-8").splitlines() if self.hist.exists() else []

        status, data = self.post("/api/pools/cooldown/release", {"model": f"{base}-high"})

        self.assertEqual(status, 200)
        on_disk = json.loads(self.cd.read_text(encoding="utf-8"))["models"]
        for key in opus_keys:
            self.assertNotIn(key, on_disk)
            self.assertNotIn(key, data["cooldowns"])
        self.assertIn("agy/gemini-4-argon-low", on_disk)
        self.assertIn("a/claude-opus-5-5-high", on_disk)
        self.assertEqual(list(Path(self.tmp.name).glob("*.tmp")), [])
        lines = self.hist.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), len(before_lines) + 1)
        rec = json.loads(lines[-1])
        self.assertEqual(rec["action"], "cooldown-release")
        self.assertEqual(len(rec["changes"]), 1)
        for key in opus_keys:
            self.assertIn(key, rec["changes"][0])

    def test_release_agy_base_frees_siblings(self) -> None:
        base = "agy/claude-opus-5-5"
        keys = [base, f"{base}-high", f"{base}-low"]
        self.cd.write_text(json.dumps(_file({k: _cooldown(srv.time.time() + 3600) for k in keys})), encoding="utf-8")
        status, data = self.post("/api/pools/cooldown/release", {"model": base})
        self.assertEqual(status, 200)
        self.assertFalse(any(k in data["cooldowns"] for k in keys))

    def test_release_agy_partial_siblings_and_absent_family_404(self) -> None:
        base = "agy/claude-opus-5-5"
        keys = [f"{base}-medium", base]
        self.cd.write_text(json.dumps(_file({k: _cooldown(srv.time.time() + 3600) for k in keys})), encoding="utf-8")
        status, data = self.post("/api/pools/cooldown/release", {"model": f"{base}-low"})
        self.assertEqual(status, 200)
        self.assertFalse(any(k in data["cooldowns"] for k in keys))
        unchanged = self.cd.read_text(encoding="utf-8")
        status2, _ = self.post("/api/pools/cooldown/release", {"model": "agy/gemini-4-argon-high"})
        self.assertEqual(status2, 404)
        self.assertEqual(self.cd.read_text(encoding="utf-8"), unchanged)

    def test_release_non_agy_keeps_exact_key_behaviour(self) -> None:
        now = srv.time.time() + 3600
        self.cd.write_text(json.dumps(_file({
            "a/claude-opus-5-5-high": _cooldown(now),
            "a/claude-opus-5-5-medium": _cooldown(now),
        })), encoding="utf-8")
        status, data = self.post("/api/pools/cooldown/release", {"model": "a/claude-opus-5-5-high"})
        self.assertEqual(status, 200)
        self.assertNotIn("a/claude-opus-5-5-high", data["cooldowns"])
        self.assertIn("a/claude-opus-5-5-medium", data["cooldowns"])

    def test_release_unknown_key_404_missing_file_404_and_no_file_created(self) -> None:
        status, data = self.post("/api/pools/cooldown/release", {"model": "a/nope"})
        self.assertEqual(status, 404)
        self.assertEqual(data.get("status"), "error")
        self.assertFalse(self.cd.exists())  # absent file: nothing is created
        self.assertFalse(self.hist.exists())

        self.cd.write_text(json.dumps(_file({"a/kept": _cooldown(srv.time.time() + 900)})),
                           encoding="utf-8")
        status2, _ = self.post("/api/pools/cooldown/release", {"model": "a/gone"})
        self.assertEqual(status2, 404)
        self.assertEqual(list(json.loads(self.cd.read_text(encoding="utf-8"))["models"]), ["a/kept"])

    def test_release_missing_model_field_400(self) -> None:
        status, data = self.post("/api/pools/cooldown/release", {})
        self.assertEqual(status, 400)
        self.assertEqual(data.get("status"), "error")


# ── Pool tab render: DOM shim + fixtures + scenario, executed by `node -e` ──
# (same shim style as HARNESS_POOL_JS in tests/test_pool_stats.py)

HARNESS_COOLDOWN_JS = r"""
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
    setAttribute(k, v) {
      node.attrs[k] = String(v);
      if (k === "id") node.id = String(v);
      if (k === "title") node.title = String(v);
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

const NOW_S = Date.now() / 1000;
let cooldownsFixture = {
  "a/glm-5.3-flash": {
    until: NOW_S + 1800,
    since: NOW_S - 600,
    reason: "5-hour usage limit reached (provider returned 429 usage)",
    pipeline_id: "pipe_1",
    task_id: "t9",
    remaining_s: 1800,
  },
};
const posts = [];

V2.api.get = async (path) => {
  if (path === "/api/pools/config") {
    return {
      fast: [
        { provider: "a", model: "glm-5.3-flash" },
        { provider: "a", model: "grok-4.7" },
        { provider: "agy", model: "gemini-4-argon" },
      ],
      fast_effort: "low",
      enabled: ["fast", "pinned"],
      pinned: { jev: false, default_job: null, default_boss: null, cards: [] },
      hash: "h1",
      history: [],
      defaults_available: true,
      cooldowns: JSON.parse(JSON.stringify(cooldownsFixture)),
    };
  }
  if (path === "/api/models/catalog") return { swarm: [], claude: [], clis: [] };
  if (path === "/api/status") return { pools: [] };
  if (path === "/api/pools/stats") {
    return {
      ledger: { path: "/Users/test/.santaclaude/model-attempts.jsonl", exists: false, first_ts: null, lines: 0, skipped_lines: 0 },
      windows: {
        "24h": { since: 1700000000, attempts: 0, errors: 0, models: [] },
        "7d": { since: 1699400000, attempts: 0, errors: 0, models: [] },
      },
    };
  }
  throw new Error("unexpected path: " + path);
};

V2.api.post = async (path, body) => {
  posts.push({ path, body });
  if (path === "/api/pools/cooldown/release") {
    const key = body && body.model;
    if (!(key in cooldownsFixture)) {
      const err = new Error("not benched: " + key);
      err.status = 404;
      throw err;
    }
    const rest = {};
    for (const k of Object.keys(cooldownsFixture)) if (k !== key) rest[k] = cooldownsFixture[k];
    cooldownsFixture = rest; // the server rewrites the file; the next GET reflects it
    return { status: "ok", changes: [key + " released (was until 2099-01-01T00:00:00+0000)"],
             cooldowns: JSON.parse(JSON.stringify(cooldownsFixture)) };
  }
  throw new Error("unexpected post: " + path);
};

function findRow(root, model) {
  return walk(root).find((n) => n.tagName === "DIV" && n.classList.contains("t-pool-row") && n.textContent.includes(model));
}

async function scenario() {
  vm.runInThisContext(fs.readFileSync(process.env.POOLJS_PATH, "utf8"), { filename: process.env.POOLJS_PATH });
  out.checks.registered = Boolean(registered && registered.id === "pool");

  const ctx = {
    params: {},
    actions: makeEl("div"),
    setParams() {},
    setFreshness() {},
    poll() {},
    toast() {},
    announce() {},
    confirm: async () => true,
  };
  const root = makeEl("div");
  registered.mount(root, ctx);
  await new Promise((r) => setTimeout(r, 50));

  const benchedRow = findRow(root, "glm-5.3-flash");
  out.checks.benched_row_found = Boolean(benchedRow);
  const tag = benchedRow && benchedRow.querySelector(".t-pool-benched");
  out.checks.tag_text = Boolean(tag) && tag.textContent.includes(" benched until ") && tag.textContent.includes("⏸");
  out.checks.tag_title = Boolean(tag) && tag.title.includes("5-hour usage limit reached (provider returned 429 usage)")
    && tag.title.includes("pipe_1") && tag.title.includes("t9");
  const rel = benchedRow && benchedRow.querySelector(".t-pool-rel");
  out.checks.release_btn = Boolean(rel) && rel.textContent.trim() === "Release" && rel.hidden === false;
  const removeBtn = benchedRow && benchedRow.querySelector(".t-pool-x");
  out.checks.controls_still_editable = Boolean(removeBtn) && removeBtn.disabled !== true;
  out.checks.header_note = root.textContent.includes(
    "1 model(s) benched by provider usage limit — released automatically at reset time");

  const otherRow = findRow(root, "grok-4.7");
  const otherTag = otherRow && otherRow.querySelector(".t-pool-benched");
  const otherRel = otherRow && otherRow.querySelector(".t-pool-rel");
  out.checks.other_row_not_benched = Boolean(otherRow) && Boolean(otherTag)
    && !otherRow.textContent.includes("benched until") && otherRel.hidden === true;

  // Release (confirm-less): POSTs the route, then refreshes config
  if (rel) rel.click();
  await new Promise((r) => setTimeout(r, 50));
  out.checks.release_posted = posts.some((p) => p.path === "/api/pools/cooldown/release"
    && p.body && p.body.model === "a/glm-5.3-flash");
  const benchedRow2 = findRow(root, "glm-5.3-flash");
  out.checks.tag_cleared_after_release = Boolean(benchedRow2) && !benchedRow2.textContent.includes("benched until");
  out.checks.note_cleared_after_release = !root.textContent.includes("model(s) benched");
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
class TestV2PoolBenchedRowRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        env = dict(os.environ, APPJS_PATH=str(APP_JS), POOLJS_PATH=str(POOL_JS))
        proc = subprocess.run(
            ["node", "-e", HARNESS_COOLDOWN_JS],
            capture_output=True, text=True, env=env, timeout=30,
        )
        try:
            cls.result = json.loads(proc.stdout)
        except json.JSONDecodeError:
            cls.fail(f"node harness produced no JSON (exit {proc.returncode})\n{proc.stderr}\n{proc.stdout}")

    def test_no_js_errors(self) -> None:
        self.assertEqual(self.result["errors"], [])

    def test_benched_row_shows_tag_and_release(self) -> None:
        c = self.result["checks"]
        self.assertTrue(c.get("registered"), f"pool tab did not register: {c}")
        self.assertTrue(c.get("benched_row_found"), f"benched row missing: {c}")
        self.assertTrue(c.get("tag_text"), f"benched tag text missing: {c}")
        self.assertTrue(c.get("tag_title"), f"benched tag title incomplete: {c}")
        self.assertTrue(c.get("release_btn"), f"Release button missing/hidden: {c}")
        self.assertTrue(c.get("controls_still_editable"), f"row controls must stay editable: {c}")
        self.assertTrue(c.get("other_row_not_benched"), f"non-benched row must not show the tag: {c}")
        self.assertTrue(c.get("header_note"), f"pool header note missing: {c}")

    def test_release_posts_and_clears_tag(self) -> None:
        c = self.result["checks"]
        self.assertTrue(c.get("release_posted"), f"Release did not POST the route: {c}")
        self.assertTrue(c.get("tag_cleared_after_release"), f"tag not cleared after release: {c}")
        self.assertTrue(c.get("note_cleared_after_release"), f"header note not cleared: {c}")


if __name__ == "__main__":
    unittest.main()

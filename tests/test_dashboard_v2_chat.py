"""Exercise the real v2 router and chat tab when leaving an open drawer."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from test_dashboard_v2_appjs import HARNESS_JS

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "dashboard" / "v2" / "static"

# Reuse the app.js test's fake DOM, adding event dispatch and selectors needed by the
# real router and chat tab. The production JavaScript is loaded unmodified below.
DOM_SHIM = HARNESS_JS.split("\ntry {\n  vm.runInThisContext", 1)[0]
SCENARIO_JS = r"""
process.on("uncaughtException", () => process.stdout.write(JSON.stringify(out), () => process.exit(1)));
const events = new Map();
function listen(target, type, callback, remove = false) {
  const key = target + ":" + type;
  const listeners = events.get(key) || [];
  if (remove) events.set(key, listeners.filter((fn) => fn !== callback));
  else { listeners.push(callback); events.set(key, listeners); }
}
function fire(target, type, event = {}) {
  for (const fn of events.get(target + ":" + type) || []) fn({
    type, target: event.target, button: 0, preventDefault() {}, stopPropagation() {},
    stopImmediatePropagation() {}, ...event,
  });
}
function nodes(root) {
  return (root.children || []).flatMap((child) => [child, ...nodes(child)]);
}
function matches(el, selector) {
  if (selector === "button, a, input, [tabindex]") return ["BUTTON", "A", "INPUT"].includes(el.tagName) || el.hasAttribute("tabindex");
  if (selector === "button") return el.tagName === "BUTTON";
  if (selector.startsWith(".")) return String(el.className).split(/\s+/).includes(selector.slice(1));
  return false;
}
const baseMakeEl = makeEl;
makeEl = function (tag) {
  const el = baseMakeEl(tag);
  el.value = "";
  const listeners = new Map();
  el.addEventListener = (type, fn) => { const list = listeners.get(type) || []; list.push(fn); listeners.set(type, list); };
  el.removeEventListener = (type, fn) => listeners.set(type, (listeners.get(type) || []).filter((item) => item !== fn));
  el.dispatchEvent = (event) => { for (const fn of listeners.get(event.type) || []) fn({
    target: el, button: 0, preventDefault() {}, stopPropagation() {}, ...event,
  }); };
  el.click = () => el.dispatchEvent({ type: "click" });
  el.focus = () => { doc.activeElement = el; };
  el.querySelector = (selector) => nodes(el).find((item) => matches(item, selector)) || null;
  el.querySelectorAll = (selector) => nodes(el).filter((item) => matches(item, selector));
  Object.defineProperty(el, "childElementCount", { get: () => el.children.filter((child) => child.nodeType === 1).length });
  return el;
};
const ids = new Map();
for (const id of ["theme-btn", "menu-btn", "sidebar", "nav", "page",
  "page-actions", "page-title", "page-purpose", "page-search", "overlays",
  "toasts", "live", "freshness", "swarm-chip", "source-chip", "loop-alert-slot"]) {
  const el = makeEl("div"); el.id = id; ids.set(id, el);
}
// Keep the real shell bootable before the parallel removal of the sync control lands.
const shellHTML = fs.readFileSync(require("node:path").join(require("node:path").dirname(process.env.APPJS_PATH), "index.html"), "utf8");
if (shellHTML.includes('id="sync-btn"')) ids.set("sync-btn", makeEl("button"));
doc.getElementById = (id) => ids.get(id) || null;
doc.addEventListener = (type, fn) => listen("document", type, fn);
doc.removeEventListener = (type, fn) => listen("document", type, fn, true);
doc.querySelectorAll = (selector) => selector === ".nav-item" ? nodes(ids.get("nav")).filter((el) => matches(el, selector)) : [];
win.addEventListener = (type, fn) => listen("window", type, fn);
win.removeEventListener = (type, fn) => listen("window", type, fn, true);
win.location.hash = "#/chat?s=session-1";
win.location.origin = "http://localhost";
win.history.pushState = (_state, _title, hash) => { win.location.hash = hash; };
win.history.replaceState = (_state, _title, hash) => { win.location.hash = hash; };
win.navigator = { onLine: true };
Object.defineProperty(globalThis, "navigator", { value: win.navigator, configurable: true });

const payloads = {
  "/api/svc/chat/sessions": { sessions: [{ session_id: "session-1", title: "A very long conversation title to test truncation in the thread header", cwd: "/project", updated: 1 }] },
  "/api/svc/chat/overview": { home: "/home/test", projects: [], permission_modes: ["bypassPermissions"], default_permission_mode: "bypassPermissions" },
  "/api/svc/chat/models": { models: [], fetched_at: 0 },
  "/api/svc/chat/ping": {},
  "/api/svc/chat/history": { session_id: "session-1", title: "A very long conversation title to test truncation in the thread header", cwd: "/project", messages: [], start: 0, end: 0, has_more: false },
  "/api/svc/chat/tail": { session_id: "session-1", busy: false, messages: [], end: 0 },
  "/api/hierarchy": { projects: [] },
  "/api/status": { workers: [] },
};
const requests = [];
globalThis.fetch = async (url, options = {}) => {
  const method = options.method || "GET";
  const path = url.split("?")[0];
  requests.push(method + " " + path);
  if (method !== "GET" || !(path in payloads)) throw new Error("Unexpected request: " + method + " " + url);
  return { ok: true, status: 200, text: async () => JSON.stringify(payloads[path]) };
};

try {
  vm.runInThisContext(fs.readFileSync(process.env.APPJS_PATH, "utf8"), { filename: process.env.APPJS_PATH });
  Object.defineProperty(globalThis, "V2", { value: win.V2, configurable: true });
  vm.runInThisContext(fs.readFileSync(process.env.CHATJS_PATH, "utf8"), { filename: process.env.CHATJS_PATH });
  win.V2.register({ id: "overview", title: "Overview", mount(host) { host.append(makeEl("p")); } });
  fire("document", "DOMContentLoaded");
} catch (error) { out.errors.push("mount: " + (error.stack || error)); }

async function scenario() {
  await new Promise((resolve) => setTimeout(resolve, 20));
  const page = ids.get("page");
  const title = nodes(page).find((el) => el.className === "chat-title");
  const settings = nodes(page).find((el) => el.tagName === "BUTTON" && el.textContent === "Settings");
  const connection = nodes(page).find((el) => el.className.includes("chat-connection"));
  out.checks.chat_mounted = Boolean(title && settings && connection);
  out.checks.title = title?.textContent;
  out.checks.title_attribute = title?.title;
  out.checks.header_controls = nodes(page).filter((el) => el.className === "chat-thread-controls").length;
  const more = nodes(page).find((el) => String(el.className).includes("chat-more"));
  out.checks.more_button = Boolean(more);
  if (more) {
    more.click();
    const menu = nodes(ids.get("overlays")).find((el) => el.className === "v2-menu");
    out.checks.more_items = menu ? nodes(menu).filter((el) => el.tagName === "BUTTON").map((el) => el.textContent) : [];
    menu?.querySelector("button")?.click();
    out.checks.thinking_pressed = nodes(page).find((el) => String(el.className).includes("chat-thinking"))?.getAttribute("aria-pressed");
    more.click();
    out.checks.menu_open = nodes(ids.get("overlays")).some((el) => el.className === "v2-menu");
  }
  out.checks.history_loaded = requests.includes("GET /api/svc/chat/history");
  win.location.hash = "#/overview";
  try { fire("window", "hashchange"); out.checks.route_changed = ids.get("page-title").textContent === "Overview"; }
  catch (error) { out.errors.push("route away without drawers: " + (error.stack || error)); }
  if (out.checks.route_changed) {
    win.location.hash = "#/chat?s=session-1";
    try { fire("window", "hashchange"); } catch (error) { out.errors.push("remount: " + (error.stack || error)); }
    await new Promise((resolve) => setTimeout(resolve, 20));
    const controls = nodes(page);
    const nextSettings = controls.find((el) => el.tagName === "BUTTON" && el.textContent === "Settings");
    const nextConnection = controls.find((el) => el.className.includes("chat-connection"));
    if (nextSettings) nextSettings.click();
    out.checks.settings_open = nodes(ids.get("overlays")).some((el) => el.className === "v2-drawer" && el.getAttribute("aria-label") === "Chat settings");
    win.location.hash = "#/overview";
    try { fire("window", "hashchange"); out.checks.route_changed_with_settings = ids.get("page-title").textContent === "Overview"; }
    catch (error) { out.errors.push("route away with settings: " + (error.stack || error)); }
    out.checks.settings_drawers_after = nodes(ids.get("overlays")).filter((el) => el.className === "v2-drawer").length;
    if (out.checks.route_changed_with_settings) {
      win.location.hash = "#/chat?s=session-1";
      try { fire("window", "hashchange"); } catch (error) { out.errors.push("remount connection: " + (error.stack || error)); }
      await new Promise((resolve) => setTimeout(resolve, 20));
      const connectionButton = nodes(page).find((el) => el.className.includes("chat-connection"));
      if (connectionButton) connectionButton.click();
      out.checks.connection_open = nodes(ids.get("overlays")).some((el) => el.className === "v2-drawer" && el.getAttribute("aria-label") === "Chat connection");
      win.location.hash = "#/overview";
      try { fire("window", "hashchange"); out.checks.route_changed_with_connection = ids.get("page-title").textContent === "Overview"; }
      catch (error) { out.errors.push("route away with connection: " + (error.stack || error)); }
    }
  }
  out.checks.open_drawers_after = nodes(ids.get("overlays")).filter((el) => el.className === "v2-drawer").length;
  out.checks.menus_after = nodes(ids.get("overlays")).filter((el) => el.className === "v2-menu").length;
  out.checks.requests = requests;
  out.checks.only_get = requests.every((request) => request.startsWith("GET "));
}
scenario().then(() => process.stdout.write(JSON.stringify(out), () => process.exit(0))).catch((error) => {
  out.errors.push("scenario: " + (error.stack || error));
  process.stdout.write(JSON.stringify(out), () => process.exit(0));
});
"""


EFFORT_SCENARIO_JS = SCENARIO_JS.split("async function scenario()", 1)[0] + r"""
const assert = require("node:assert/strict");
const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
const page = ids.get("page");
const effort = () => nodes(page).find((el) => el.id === "composer-effort");
const button = (text) => nodes(page).find((el) => el.tagName === "BUTTON" && el.textContent === text);
const change = (control, value) => { control.value = value; control.dispatchEvent({ type: "change" }); };
const originalFetch = globalThis.fetch;
const posts = [];
let finishSave;
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET") === "GET") return originalFetch(url, options);
  const body = JSON.parse(options.body); posts.push({ url, body });
  if (url.endsWith("/settings")) return new Promise((resolve) => { finishSave = (ok) => resolve({
    ok, status: ok ? 200 : 500, text: async () => JSON.stringify(ok ? { ok: true } : { error: "save rejected" }),
  }); });
  if (url.endsWith("/send")) return { ok: true, status: 200, text: async () => JSON.stringify({ session_id: "new-chat" }) };
  throw new Error("Unexpected POST " + url);
};
payloads["/api/svc/chat/history"].effort = "high";
(async () => {
  await tick();
  assert.ok(effort(), "v2 composer must expose Effort");
  assert.deepEqual(effort().children.map((el) => el.getAttribute("value")), ["", "low", "medium", "high", "xhigh", "max"]);
  assert.equal(effort().value, "high", "resumed history effort");
  button("Settings").click();
  const settingsEffort = nodes(ids.get("overlays")).find((el) => el.className === "chat-effort");
  assert.equal(settingsEffort.value, "high");
  change(effort(), "max");
  assert.ok(effort().disabled && settingsEffort.disabled && button("Send").disabled);
  assert.deepEqual(posts.at(-1).body, { session_id: "session-1", effort: "max" });
  finishSave(true); await tick();
  assert.equal(effort().value, "max"); assert.equal(settingsEffort.value, "max");
  assert.equal(effort().disabled, false);
  change(settingsEffort, "low"); finishSave(false); await tick();
  assert.equal(effort().value, "max"); assert.equal(settingsEffort.value, "max");
  assert.ok(nodes(ids.get("toasts")).some((el) => el.textContent.includes("Effort not saved")));
  change(effort(), "medium");
  button("New chat").click(); finishSave(true); await tick();
  assert.equal(effort().value, "", "late save must not leak to the new chat");
  change(effort(), "xhigh"); await tick();
  assert.equal(effort().value, "xhigh");
  const composer = nodes(page).find((el) => el.tagName === "TEXTAREA");
  composer.value = "new no-project fixture";
  button("Send").click();
  assert.ok(effort().disabled, "sending disables effort");
  await tick();
  const sent = posts.find((post) => post.url.endsWith("/send")).body;
  assert.equal(sent.effort, "xhigh"); assert.equal(sent.cwd, undefined);
  assert.equal(sent.session_id, undefined);
  payloads["/api/svc/chat/tail"].busy = true;
  win.location.hash = "#/overview"; fire("window", "hashchange");
  assert.equal(doc.documentElement.classList.contains("chat-workspace"), false);
  win.location.hash = "#/chat?s=session-1"; fire("window", "hashchange"); await tick();
  assert.ok(effort().disabled, "busy resumed chat disables effort without hiding it");
  process.stdout.write("effort scenarios passed", () => process.exit(0));
})().catch((error) => { console.error(error.stack); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_chat_composer_effort() -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), CHATJS_PATH=str(STATIC / "tabs" / "chat.js"))
    result = subprocess.run(["node", "-e", DOM_SHIM + EFFORT_SCENARIO_JS], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "effort scenarios passed" in result.stdout


STEER_SCENARIO_JS = SCENARIO_JS.split("async function scenario()", 1)[0] + r"""
const assert = require("node:assert/strict");
const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
const page = ids.get("page");
const composer = () => nodes(page).find((el) => el.tagName === "TEXTAREA");
const button = (text) => nodes(page).find((el) => el.tagName === "BUTTON" && el.textContent === text);
const originalFetch = globalThis.fetch;
const posts = [];
let steerResponse = { ok: true, status: 200, body: { status: "ok", steered: true } };

const QUEUED = "queued — delivered at next tool step (or after current reply)";
const INTERRUPTING = "interrupting — sending now";
const tail = payloads["/api/svc/chat/tail"];
const rows = () => nodes(page).filter((el) => String(el.className).includes("chat-message") && el.tagName === "ARTICLE");
const meta = (text) => rows().find((el) => el.textContent.includes(text))
  ?.children.find((c) => c.className === "chat-message-meta")?.textContent;
// The shell's pollers re-run when the document becomes visible: a /tail poll without waiting 2.5 s.
const poll = async () => { fire("document", "visibilitychange"); await tick(); };

globalThis.matchMedia = win.matchMedia = (q) => ({
  matches: q === "(min-width: 900px) and (pointer: fine)",
  media: q,
  addEventListener() {},
  removeEventListener() {},
  addListener() {},
  removeListener() {},
});

globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET") === "GET") return originalFetch(url, options);
  const body = JSON.parse(options.body);
  posts.push({ url, body });
  if (url.endsWith("/steer")) {
    const r = steerResponse;
    return { ok: r.ok, status: r.status, text: async () => JSON.stringify(r.body) };
  }
  if (url.endsWith("/send")) {
    return { ok: true, status: 200, text: async () => JSON.stringify({ status: "ok", session_id: "session-1", busy: true }) };
  }
  if (url.endsWith("/stop")) {
    return { ok: true, status: 200, text: async () => JSON.stringify({ status: "ok", stopped: true }) };
  }
  throw new Error("Unexpected POST " + url);
};

payloads["/api/svc/chat/sessions"].sessions[0].busy = true;
tail.busy = true;

(async () => {
  await tick();
  const ta = composer();
  assert.ok(ta, "composer textarea must exist");
  assert.equal(Boolean(ta.disabled), false, "composer stays enabled while busy");

  const steerBtn = button("Steer");
  const stopBtn = button("Stop");
  assert.ok(steerBtn, "primary button must be labelled Steer while busy");
  assert.equal(steerBtn.getAttribute("aria-label"), "Send to running turn");
  const steerTitle = String(steerBtn.title ?? steerBtn.getAttribute("title") ?? "");
  assert.ok(steerTitle.includes("Alt+Enter"), "Steer title must document the Alt+Enter soft steer: " + steerTitle);
  assert.equal(steerBtn.disabled, true, "Steer button disabled when composer is empty");
  assert.ok(stopBtn && !stopBtn.hidden, "Stop button must be visible while busy");

  // 1. Enter while busy with empty composer must NOT call /stop or /steer
  ta.value = "   ";
  ta.dispatchEvent({ type: "input" });
  ta.dispatchEvent({ type: "keydown", key: "Enter", shiftKey: false });
  await tick();
  assert.deepEqual(posts, [], "Enter with empty text while busy must not call /stop or /steer");

  // 2. Enter while busy with text is an interrupting steer (Approach A): /steer gets interrupt: true
  ta.value = "steer message one";
  ta.dispatchEvent({ type: "input" });
  assert.equal(steerBtn.disabled, false, "Steer button enabled when composer has text");
  ta.dispatchEvent({ type: "keydown", key: "Enter", shiftKey: false });
  await tick();
  assert.equal(posts.length, 1);
  assert.ok(posts[0].url.endsWith("/api/svc/chat/steer"));
  assert.deepEqual(posts[0].body, { session_id: "session-1", prompt: "steer message one", interrupt: true });
  assert.equal(ta.value, "", "draft cleared after 200 from /steer");
  const pendingTexts = nodes(page)
    .filter((el) => String(el.className).includes("chat-pending"))
    .map((el) => el.textContent);
  assert.ok(pendingTexts.some((t) => t.includes("steer message one")), "steered message shown as pending user bubble");

  // 3. Alt+Enter while busy is a soft steer: interrupt: false — queued for the next tool step
  steerResponse = { ok: true, status: 200, body: { status: "ok", steered: true, input_seq: 1, input_pid: 4242 } };
  ta.value = "soft steer message";
  ta.dispatchEvent({ type: "input" });
  ta.dispatchEvent({ type: "keydown", key: "Enter", shiftKey: false, altKey: true });
  await tick();
  assert.equal(posts.length, 2);
  assert.ok(posts[1].url.endsWith("/api/svc/chat/steer"));
  assert.deepEqual(posts[1].body, { session_id: "session-1", prompt: "soft steer message", interrupt: false });
  assert.ok(meta("soft steer message").includes(QUEUED), meta("soft steer message"));

  // 4. An interrupting steer (interrupted: true) shows the interrupting label until /tail acks its seq
  steerResponse = { ok: true, status: 200, body: { status: "ok", steered: true, interrupted: true, input_seq: 2, input_pid: 4242 } };
  ta.value = "interrupt steer message";
  ta.dispatchEvent({ type: "input" });
  ta.dispatchEvent({ type: "keydown", key: "Enter", shiftKey: false });
  await tick();
  assert.equal(posts.length, 3);
  assert.deepEqual(posts[2].body, { session_id: "session-1", prompt: "interrupt steer message", interrupt: true });
  assert.ok(meta("interrupt steer message").includes(INTERRUPTING), meta("interrupt steer message"));
  Object.assign(tail, { inputs_sent: 1, inputs_acked: 1, input_pid: 4242 }); await poll();
  assert.ok(meta("interrupt steer message").includes(INTERRUPTING),
    "inputs_acked 1 must not deliver seq 2: " + meta("interrupt steer message"));
  tail.inputs_acked = 2; await poll();
  const deliveredMeta = meta("interrupt steer message");
  assert.ok(deliveredMeta.includes("delivered") && !deliveredMeta.includes(INTERRUPTING), deliveredMeta);

  // 5. 409 from /steer falls back to /send with the same prompt
  steerResponse = { ok: false, status: 409, body: { status: "error", steered: false, message: "no running turn to steer" } };
  ta.value = "fallback after turn ended";
  ta.dispatchEvent({ type: "input" });
  ta.dispatchEvent({ type: "keydown", key: "Enter", shiftKey: false });
  await tick();
  assert.equal(posts.length, 5, "409 from /steer must trigger fallback POST to /send");
  assert.ok(posts[3].url.endsWith("/api/svc/chat/steer"));
  assert.deepEqual(posts[3].body, { session_id: "session-1", prompt: "fallback after turn ended", interrupt: true });
  assert.ok(posts[4].url.endsWith("/api/svc/chat/send"));
  assert.equal(posts[4].body.session_id, "session-1");
  assert.equal(posts[4].body.prompt, "fallback after turn ended");
  assert.equal(ta.value, "", "draft cleared after fallback /send succeeds");

  // 6. Non-409 error from /steer keeps draft and shows Couldn't steer error
  steerResponse = { ok: false, status: 500, body: { status: "error", message: "pipe broken" } };
  ta.value = "keep this draft";
  ta.dispatchEvent({ type: "input" });
  ta.dispatchEvent({ type: "keydown", key: "Enter", shiftKey: false });
  await tick();
  assert.equal(posts.length, 6);
  assert.ok(posts[5].url.endsWith("/api/svc/chat/steer"));
  assert.equal(ta.value, "keep this draft", "draft preserved on non-409 steer error");
  const errEl = nodes(page).find((el) => el.className === "chat-error");
  const errText = errEl ? errEl.children.map((c) => c.textContent).join(" ") : "";
  assert.ok(errEl && !errEl.hidden && errText.includes("Couldn't steer: pipe broken"), errText);

  // 7. Clicking Stop button calls /stop
  stopBtn.click();
  await tick();
  assert.ok(posts.at(-1).url.endsWith("/api/svc/chat/stop"));
  assert.deepEqual(posts.at(-1).body, { session_id: "session-1" });

  process.stdout.write("steer scenarios passed", () => process.exit(0));
})().catch((error) => { console.error(error.stack); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_chat_steer_while_busy() -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), CHATJS_PATH=str(STATIC / "tabs" / "chat.js"))
    result = subprocess.run(["node", "-e", DOM_SHIM + STEER_SCENARIO_JS], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "steer scenarios passed" in result.stdout


DELIVERY_SCENARIO_JS = SCENARIO_JS.split("async function scenario()", 1)[0] + r"""
const assert = require("node:assert/strict");
const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
const page = ids.get("page");
const composer = () => nodes(page).find((el) => el.tagName === "TEXTAREA");
const button = (text) => nodes(page).find((el) => el.tagName === "BUTTON" && el.textContent === text);
const originalFetch = globalThis.fetch;
globalThis.matchMedia = win.matchMedia = (q) => ({ matches: q === "(min-width: 900px) and (pointer: fine)", media: q,
  addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
const QUEUED = "queued — delivered at next tool step (or after current reply)";
let seq = 0;
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET") === "GET") return originalFetch(url, options);
  const ok = (body) => ({ ok: true, status: 200, text: async () => JSON.stringify(body) });
  if (url.endsWith("/steer")) return ok({ status: "ok", steered: true, input_seq: ++seq, input_pid: 111 });
  if (url.endsWith("/send")) return ok({ session_id: "session-1", busy: true });
  if (url.endsWith("/stop")) return ok({ status: "ok", stopped: true });
  throw new Error("Unexpected POST " + url);
};
payloads["/api/svc/chat/sessions"].sessions[0].busy = true;
const tail = payloads["/api/svc/chat/tail"];
Object.assign(tail, { busy: true, inputs_sent: 0, inputs_acked: 0, input_pid: 111 });
// Stop re-runs loadTail, which is the way these tests drive a poll without waiting 2.5s.
const poll = async () => { button("Stop").click(); await tick(); };
const rows = () => nodes(page).filter((el) => String(el.className).includes("chat-message") && el.tagName === "ARTICLE");
const row = (text) => rows().find((el) => el.textContent.includes(text));
const meta = (text) => row(text)?.children.find((c) => c.className === "chat-message-meta")?.textContent;
const steer = async (text) => {
  const ta = composer(); ta.value = text; ta.dispatchEvent({ type: "input" });
  // Alt+Enter = soft steer (interrupt: false): the queued-at-next-tool-step label this scenario pins down.
  ta.dispatchEvent({ type: "keydown", key: "Enter", shiftKey: false, altKey: true }); await tick();
};

(async () => {
  await tick();
  // 1. Accepted steer stays queued until the ack reaches its seq for the SAME pid.
  await steer("steer one");
  assert.ok(row("steer one").className.includes("chat-pending"));
  assert.ok(meta("steer one").includes(QUEUED), meta("steer one"));
  tail.inputs_sent = 1; await poll();
  assert.ok(meta("steer one").includes(QUEUED), "sent but not acked is still queued: " + meta("steer one"));
  Object.assign(tail, { inputs_acked: 1, input_pid: 222 }); await poll();
  assert.ok(meta("steer one").includes(QUEUED), "ack from another pid must not confirm: " + meta("steer one"));
  Object.assign(tail, { inputs_acked: 1, input_pid: 111 }); await poll();
  assert.ok(meta("steer one").includes("delivered") && !meta("steer one").includes("queued"), meta("steer one"));

  // 2. Transcript echo arriving before the ack keeps the queued state and carries pid/seq over.
  await steer("steer two");
  tail.messages = [{ uuid: "u-two", sender: "user", steer: true, blocks: [{ type: "text", text: "steer two" }] }];
  tail.end = 10; tail.inputs_sent = 2; await poll();
  assert.equal(rows().filter((el) => el.textContent.includes("steer two")).length, 1, "pending bubble deduped against transcript");
  assert.ok(!row("steer two").className.includes("chat-pending"), "now the transcript message");
  assert.ok(meta("steer two").includes(QUEUED), "echo before ack is not delivery: " + meta("steer two"));
  Object.assign(tail, { messages: [], inputs_acked: 2 }); await poll();
  assert.ok(meta("steer two").includes("delivered"), meta("steer two"));
  Object.assign(tail, { inputs_acked: 0, input_pid: 333 }); await poll();
  assert.equal(meta("steer two"), "You · delivered", "a later process must not revoke observed delivery");

  // 3. Reload without correlation says Steer, not delivered.
  payloads["/api/svc/chat/history"].messages = [{ uuid: "u-old", sender: "user", steer: true, blocks: [{ type: "text", text: "old steer" }] }];
  button("New chat").click(); win.location.hash = "#/overview"; fire("window", "hashchange");
  win.location.hash = "#/chat?s=session-1"; fire("window", "hashchange"); await tick();
  assert.equal(meta("old steer"), "You · Steer");

  // 4. Turn ends with no ack and no transcript echo: the bubble stays, labelled unconfirmed.
  tail.busy = true; Object.assign(tail, { inputs_sent: 0, inputs_acked: 0, input_pid: 111 }); seq = 0;
  await poll();
  await steer("steer three");
  assert.ok(meta("steer three").includes(QUEUED));
  Object.assign(tail, { busy: false, result: {} }); await poll();
  assert.ok(row("steer three"), "unmatched pending bubble must not be silently deleted");
  assert.ok(meta("steer three").includes("unconfirmed"), meta("steer three"));
  Object.assign(tail, { busy: true, input_pid: 444, inputs_acked: 0, result: null });
  await steer("new turn");
  assert.ok(meta("steer three").includes("unconfirmed"), "a new turn must not requeue an old unconfirmed steer");
  process.stdout.write("delivery scenarios passed", () => process.exit(0));
})().catch((error) => { console.error(error.stack); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_chat_steer_delivery_status() -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), CHATJS_PATH=str(STATIC / "tabs" / "chat.js"))
    result = subprocess.run(["node", "-e", DOM_SHIM + DELIVERY_SCENARIO_JS], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "delivery scenarios passed" in result.stdout


# Inputs accepted while a turn is finishing: /steer and /send answer 200 {queued: true, queued_id}; /tail reports
# followup_inputs [{id, status, input_pid, input_seq}]; Stop answers dropped_ids. Each case runs in its own node
# process against the real app.js + chat.js, so one failing behaviour never hides another.
FOLLOWUP_PRELUDE_JS = SCENARIO_JS.split("async function scenario()", 1)[0] + r"""
const assert = require("node:assert/strict");
const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
const page = ids.get("page");
const composer = () => nodes(page).find((el) => el.tagName === "TEXTAREA");
const button = (text) => nodes(page).find((el) => el.tagName === "BUTTON" && el.textContent === text);
const originalFetch = globalThis.fetch;
globalThis.matchMedia = win.matchMedia = (q) => ({ matches: q === "(min-width: 900px) and (pointer: fine)", media: q,
  addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
globalThis.FileReader = class { readAsDataURL() { setTimeout(() => { this.result = "data:text/plain;base64,QUJD"; this.onload(); }, 0); } };
const FOLLOWUP = "queued — sends when this turn ends";
const posts = [];
const replies = [];  // queued handlers for the next POSTs, in order; each returns { status, body } or a Promise of it
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET") === "GET") return originalFetch(url, options);
  const body = JSON.parse(options.body); posts.push({ url, body });
  const handler = replies.shift();
  if (!handler) throw new Error("Unexpected POST " + url);
  const r = await handler(url, body);
  return { ok: r.status < 400, status: r.status, text: async () => JSON.stringify(r.body) };
};
const reply = (status, body) => replies.push(() => ({ status, body }));
payloads["/api/svc/chat/sessions"].sessions[0].busy = true;
const tail = payloads["/api/svc/chat/tail"];
Object.assign(tail, { busy: true, inputs_sent: 1, inputs_acked: 1, input_pid: 100, followup_inputs: [], dropped_inputs: 0 });
// The shell's real poller re-runs every loader when the document becomes visible: a poll without waiting 2.5 s.
const poll = async () => { fire("document", "visibilitychange"); await tick(); };
const rows = () => nodes(page).filter((el) => String(el.className).includes("chat-message") && el.tagName === "ARTICLE");
const rowsWith = (text) => rows().filter((el) => el.textContent.includes(text));
const meta = (text) => rowsWith(text)[0]?.children.find((c) => c.className === "chat-message-meta")?.textContent;
const type = (text) => { const ta = composer(); ta.value = text; ta.dispatchEvent({ type: "input" }); };
const enter = async (text) => { type(text); composer().dispatchEvent({ type: "keydown", key: "Enter", shiftKey: false }); await tick(); };
const queue = async (id, text) => { reply(200, { status: "ok", steered: false, queued: true, queued_id: id }); await enter(text); };
const toasts = () => nodes(ids.get("toasts")).map((el) => el.textContent).join(" | ");
const chips = () => nodes(page).filter((el) => el.className === "chat-attachment-name").map((el) => el.textContent);
const attach = async (name) => {
  const input = nodes(page).find((el) => el.tagName === "INPUT" && el.getAttribute("type") === "file");
  input.files = [{ name, type: "text/plain", size: 3 }];
  input.dispatchEvent({ type: "change" }); await tick();
};
"""

FOLLOWUP_CASES = {
    "attachments_without_text": r"""
  await attach("notes.txt");
  reply(409, { status: "error", steered: false });
  reply(200, { session_id: "session-1", busy: true });
  await enter("");
  assert.equal(posts.length, 2);
  for (const { body } of posts) {
    assert.equal(body.prompt, "");
    assert.equal(body.attachments[0].name, "notes.txt");
  }
""",
    "steer_queued_label": r"""
  // /steer in the finishing window answers 200 queued:true: accepted, no fallback, bubble labelled for the next turn.
  await queue("q1", "finish window one");
  assert.equal(posts.length, 1, "queued:true is accepted; no fallback /send");
  assert.ok(posts[0].url.endsWith("/steer"));
  assert.ok(nodes(page).find((el) => el.className === "chat-error").hidden, "queued:true is not an error");
  assert.equal(composer().value, "", "accepted queued input clears the draft");
  assert.equal(meta("finish window one"), "You · " + FOLLOWUP);
  tail.followup_inputs = [{ id: "q1", status: "queued", input_pid: null, input_seq: null }]; await poll();
  assert.equal(meta("finish window one"), "You · " + FOLLOWUP, "still queued while the record says queued");
""",
    "send_queued_label": r"""
  // /steer 409 then /send lands in the window: /send answers queued:true as well.
  reply(409, { status: "error", steered: false, message: "no running turn to steer" });
  reply(200, { status: "ok", session_id: "session-1", busy: true, steered: false, queued: true, queued_id: "q3" });
  await enter("send queued");
  assert.equal(posts.length, 2);
  assert.equal(meta("send queued"), "You · " + FOLLOWUP);
""",
    "idle_fallback": r"""
  // Compatibility guard: a genuinely idle chat (409) still sends immediately and is not labelled queued.
  reply(409, { status: "error", steered: false, message: "no running turn to steer" });
  reply(200, { session_id: "session-1", busy: true });
  await enter("idle fallback");
  assert.ok(posts[0].url.endsWith("/steer") && posts[1].url.endsWith("/send"), posts.map((p) => p.url).join(","));
  assert.equal(posts[1].body.prompt, "idle fallback");
  assert.ok(!String(meta("idle fallback")).includes("queued"), meta("idle fallback"));
""",
    "ack_after_pid_switch": r"""
  // queued_id -> sent on the follow-up pid/seq; replay ack on that pid = delivered; later PID switches keep it.
  await queue("q1", "finish window one");
  Object.assign(tail, { input_pid: 200, inputs_sent: 1, inputs_acked: 0,
    followup_inputs: [{ id: "q1", status: "sent", input_pid: 200, input_seq: 1 }] }); await poll();
  assert.equal(meta("finish window one"), "You · sent", "written to the follow-up process, not yet replayed");
  tail.inputs_acked = 1; await poll();
  assert.equal(meta("finish window one"), "You · delivered");
  Object.assign(tail, { input_pid: 300, inputs_sent: 1, inputs_acked: 0 }); await poll();
  assert.equal(meta("finish window one"), "You · delivered", "a later process must not revoke observed delivery");
  tail.messages = [{ uuid: "u-q1", sender: "user", blocks: [{ type: "text", text: "finish window one" }] }]; tail.end = 5; await poll();
  assert.equal(rowsWith("finish window one").length, 1, "transcript echo replaces the bubble");
  assert.equal(meta("finish window one"), "You · delivered");
""",
    "record_delivered": r"""
  // The record's own status delivered (counter ack never observed by this poller) is delivery too.
  await queue("q2", "status only");
  tail.followup_inputs = [{ id: "q2", status: "delivered", input_pid: 400, input_seq: 1 }];
  Object.assign(tail, { input_pid: 500, inputs_acked: 0 }); await poll();
  assert.equal(meta("status only"), "You · delivered");
""",
    "merged_bubbles": r"""
  // Several queued prompts arrive as ONE transcript user message: one row, no leftover bubble, every id tracked.
  await queue("q3", "first merged ask");
  await queue("q4", "second merged ask");
  Object.assign(tail, { input_pid: 600, inputs_sent: 1, inputs_acked: 0, followup_inputs: [
    { id: "q3", status: "sent", input_pid: 600, input_seq: 1 }, { id: "q4", status: "sent", input_pid: 600, input_seq: 1 }],
    messages: [{ uuid: "u-merged", sender: "user", blocks: [{ type: "text", text: "first merged ask\n\nsecond merged ask" }] }], end: 9 });
  await poll();
  assert.equal(rows().length, 1, "one row for the merged message: " + rows().map((r) => r.textContent).join(" | "));
  assert.ok(!rows()[0].className.includes("chat-pending"), "the transcript row replaced both bubbles");
  assert.equal(meta("second merged ask"), "You · sent");
  Object.assign(tail, { messages: [], inputs_acked: 1 }); await poll();
  assert.equal(meta("second merged ask"), "You · delivered", "both merged ids acked -> delivered");
""",
    "tail_race": r"""
  // The follow-up record and the transcript echo arrive before the /steer response names the queued id.
  let release;
  replies.push(() => new Promise((resolve) => { release = () => resolve({ status: 200, body: { status: "ok", steered: false, queued: true, queued_id: "q5" } }); }));
  type("race prompt"); composer().dispatchEvent({ type: "keydown", key: "Enter", shiftKey: false }); await tick();
  Object.assign(tail, { input_pid: 700, inputs_sent: 1, inputs_acked: 1,
    followup_inputs: [{ id: "q5", status: "delivered", input_pid: 700, input_seq: 1 }],
    messages: [{ uuid: "u-race", sender: "user", blocks: [{ type: "text", text: "race prompt" }] }], end: 12 });
  await poll();
  release(); await tick(); await tick();
  assert.equal(rowsWith("race prompt").length, 1, "no duplicate bubble after the late response");
  assert.equal(meta("race prompt"), "You · delivered");
""",
    "stop_restores_draft": r"""
  // Stop drops a queued input while the tail still says busy: unconfirmed; text and file return to an empty composer.
  await attach("notes.txt");
  assert.deepEqual(chips(), ["notes.txt"]);
  await queue("q6", "dropped prompt");
  assert.equal(composer().value, ""); assert.deepEqual(chips(), []);
  reply(200, { status: "ok", stopped: true, dropped_inputs: 1, dropped_ids: ["q6"] });
  button("Stop").click(); await tick();
  assert.ok(posts.at(-1).url.endsWith("/stop"));
  assert.equal(meta("dropped prompt"), "You · unconfirmed", "dropped by Stop even though the tail still says busy");
  assert.equal(composer().value, "dropped prompt", "draft restored into the empty composer");
  assert.deepEqual(chips(), ["notes.txt"], "attachments restored");
  assert.ok(toasts().includes("returned to the composer"), toasts());
""",
    "stop_keeps_newer_draft": r"""
  // A drop reported after the user started a new draft never overwrites it, and the bubble is never re-adopted.
  await queue("q7", "second dropped");
  type("my newer draft");
  tail.followup_inputs = [{ id: "q7", status: "dropped", input_pid: null, input_seq: null }]; tail.dropped_inputs = 1;
  await poll();
  assert.equal(meta("second dropped"), "You · unconfirmed");
  assert.equal(composer().value, "my newer draft", "a newer draft must survive the drop");
  assert.ok(toasts().includes("Your new draft was kept"), toasts());
  tail.messages = [{ uuid: "u-later", sender: "user", blocks: [{ type: "text", text: "second dropped" }] }]; tail.end = 20;
  await poll();
  assert.equal(rowsWith("second dropped").filter((el) => el.className.includes("chat-pending")).length, 1, "dropped bubble kept");
""",
}


def followup_case_js(name: str) -> str:
    return DOM_SHIM + FOLLOWUP_PRELUDE_JS + "(async () => {\n  await tick();\n" + FOLLOWUP_CASES[name] + (
        "  process.stdout.write(\"followup case passed: " + name + "\", () => process.exit(0));\n"
        "})().catch((error) => { console.error(error.stack); process.exit(1); });\n")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
@pytest.mark.parametrize("case", sorted(FOLLOWUP_CASES))
def test_chat_followup_queue(case: str) -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), CHATJS_PATH=str(STATIC / "tabs" / "chat.js"))
    result = subprocess.run(["node", "-e", followup_case_js(case)], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    assert f"followup case passed: {case}" in result.stdout


SELECTION_AND_DRAWERS_JS = SCENARIO_JS.split("async function scenario()", 1)[0].replace(
    'win.location.hash = "#/chat?s=session-1";',
    r"""
const lastSession = "santa.v2.chat.lastSession";
localStorage.setItem(lastSession, "stale-session");
const lastSessionAccess = [];
for (const method of ["getItem", "setItem", "removeItem"]) {
  const original = localStorage[method];
  localStorage[method] = (key, ...args) => {
    if (key === lastSession) lastSessionAccess.push(method);
    return original(key, ...args);
  };
}
win.location.hash = "#/chat";
""",
) + r"""
const assert = require("node:assert/strict");
const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
const page = ids.get("page"), overlays = ids.get("overlays");
const find = (cls, root = page) => nodes(root).find((el) => matches(el, "." + cls));
const text = (label, root) => nodes(root).find((el) => el.textContent === label);
const button = (label, root) => nodes(root).find((el) => el.tagName === "BUTTON" && el.textContent === label);
const control = (label, root) => nodes(root).find((el) => el.getAttribute?.("aria-label") === label);
const title = () => find("chat-title").textContent;
const drawers = () => nodes(overlays).filter((el) => matches(el, ".v2-drawer"));
function drawer(name) {
  assert.deepEqual(drawers().map((el) => el.getAttribute("aria-label")), [name]);
  return drawers()[0];
}
async function locationChange(hash, type = "hashchange") {
  win.location.hash = hash;
  fire("window", type);
  await tick();
  assert.equal(win.location.hash, hash, "location-driven selection must not rewrite the URL");
}
const originalFetch = globalThis.fetch;
const historySessions = [], posts = [];
payloads["/api/svc/chat/models"].models = [{ id: "provider/catalog-model" }];
globalThis.fetch = async (url, options = {}) => {
  const req = new URL(url, win.location.origin);
  if (req.pathname.endsWith("/history")) historySessions.push(req.searchParams.get("session_id"));
  if (options.method !== "POST") return originalFetch(url, options);
  const body = JSON.parse(options.body);
  posts.push({ path: req.pathname, body });
  let response = {};
  if (req.pathname.endsWith("/send")) {
    const created = { session_id: "created-chat", title: body.prompt, model: body.model };
    payloads["/api/svc/chat/sessions"].sessions.push(created);
    payloads["/api/svc/chat/history"] = { ...created, messages: [], end: 0 };
    payloads["/api/svc/chat/tail"] = { session_id: created.session_id, busy: false, messages: [] };
    response = { session_id: created.session_id };
  } else if (req.pathname.endsWith("/delete")) {
    const listing = payloads["/api/svc/chat/sessions"];
    listing.sessions = listing.sessions.filter((el) => el.session_id !== body.session_id);
  } else assert.ok(req.pathname.endsWith("/settings"), req.pathname);
  return { ok: true, status: 200, text: async () => JSON.stringify(response) };
};
(async () => {
  await tick();
  assert.deepEqual(out.errors, []);
  assert.equal(title(), "New chat");
  assert.equal(win.location.hash, "#/chat");
  assert.ok(find("chat-session-link"), "sessions are listed even though none is opened");
  assert.deepEqual(historySessions, []);

  find("chat-settings-button").click();
  let panel = drawer("Chat settings");
  for (const label of ["Working directory", "Permission mode", "Effort"]) assert.ok(text(label, panel), label);
  for (const label of ["Backend harness", "Model", "Session ID", "Delete this chat"]) assert.ok(!text(label, panel), label);
  assert.ok(!control("Model", panel));
  assert.ok(!requests.includes("GET /api/svc/chat/models"), "Chat settings does not fetch models");

  find("chat-model-settings-button").click();
  panel = drawer("Model");
  await tick();
  for (const label of ["Working directory", "Permission mode", "Effort", "Backend harness"]) assert.ok(!text(label, panel), label);
  assert.ok(control("Model", panel));
  assert.ok(text("provider/catalog-model", panel));
  button("Refresh", panel).click();
  const filter = control("Filter models", panel);
  filter.value = "custom/test-model";
  filter.dispatchEvent({ type: "input" });
  button("Use custom ID custom/test-model", panel).click();
  await tick();
  assert.ok(text("Saved for new chats", panel));
  assert.ok(text("Recent 1", panel));
  assert.equal(find("chat-model-name").textContent, "custom/test-model");
  assert.deepEqual(posts, [], "new-chat model is a local preference");

  find("chat-connection").click();
  drawer("Chat connection");
  find("chat-model-button").click();
  drawer("Model");
  find("chat-session-link").click();
  await tick();
  assert.equal(win.location.hash, "#/chat?s=session-1");
  assert.deepEqual(drawers(), [], "changing chat closes the model drawer");
  assert.deepEqual(historySessions, ["session-1"]);
  assert.equal(title(), payloads["/api/svc/chat/history"].title);

  find("chat-settings-button").click();
  panel = drawer("Chat settings");
  for (const label of ["Permission mode", "Effort", "Session ID", "Delete this chat"]) assert.ok(text(label, panel), label);
  for (const label of ["Working directory", "Backend harness", "Model"]) assert.ok(!text(label, panel), label);
  assert.ok(!control("Model", panel));
  find("chat-model-button").click();
  panel = drawer("Model");
  const select = control("Model", panel);
  select.value = "provider/catalog-model";
  select.dispatchEvent({ type: "change" });
  assert.ok(text("Saving…", panel));
  await tick();
  assert.ok(text("Saved for this chat", panel));
  assert.deepEqual(posts, [{ path: "/api/svc/chat/settings", body: { session_id: "session-1", model: "provider/catalog-model" } }]);
  assert.equal(find("chat-model-name").textContent, "provider/catalog-model");
  find("chat-settings-button").click();
  drawer("Chat settings");
  find("chat-model-settings-button").click();
  drawer("Model");

  await locationChange("#/chat", "popstate");
  assert.equal(title(), "New chat");
  assert.deepEqual(drawers(), []);
  assert.equal(find("chat-model-name").textContent, "custom/test-model");
  await locationChange("#/chat?s=session-1", "popstate");
  assert.equal(title(), payloads["/api/svc/chat/history"].title);
  find("chat-model-settings-button").click();
  drawer("Model");
  await locationChange("#/overview");
  assert.deepEqual(drawers(), [], "unmount closes the model drawer");
  await locationChange("#/chat?s=session-1");
  assert.equal(title(), payloads["/api/svc/chat/history"].title);
  assert.deepEqual(historySessions, ["session-1", "session-1", "session-1"]);
  await locationChange("#/overview");
  await locationChange("#/chat");
  assert.equal(title(), "New chat");
  assert.equal(historySessions.length, 3, "plain chat remount must not load history");

  const composer = nodes(page).find((el) => el.tagName === "TEXTAREA");
  composer.value = "A new conversation";
  composer.dispatchEvent({ type: "input" });
  button("Send", page).click();
  await tick();
  assert.equal(win.location.hash, "#/chat?s=created-chat");
  assert.equal(title(), "A new conversation");
  assert.equal(posts.at(-1).body.session_id, undefined);
  assert.equal(posts.at(-1).body.model, "custom/test-model");
  find("chat-settings-button").click();
  button("Delete this chat", drawer("Chat settings")).click();
  button("Delete chat", overlays).click();
  await tick();
  assert.equal(posts.at(-1).path, "/api/svc/chat/delete");
  assert.deepEqual(posts.at(-1).body, { session_id: "created-chat" });
  assert.equal(new URLSearchParams(win.location.hash.split("?")[1]).has("s"), false);
  assert.equal(title(), "New chat");
  assert.deepEqual(lastSessionAccess, [], "the old storage key must not be used");
  process.stdout.write("selection and drawers passed", () => process.exit(0));
})().catch((error) => { console.error(error.stack); process.exit(1); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_chat_new_default_and_separate_model_drawer() -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), CHATJS_PATH=str(STATIC / "tabs" / "chat.js"))
    result = subprocess.run(["node", "-e", DOM_SHIM + SELECTION_AND_DRAWERS_JS], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "selection and drawers passed" in result.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH — cannot run the real app.js and chat.js")
def test_chat_route_unmount_closes_open_drawers() -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), CHATJS_PATH=str(STATIC / "tabs" / "chat.js"))
    result = subprocess.run(["node", "-e", DOM_SHIM + SCENARIO_JS], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    assert result.stdout, f"node produced no report; stderr: {result.stderr}"
    report = json.loads(result.stdout)
    assert report["checks"]["chat_mounted"], json.dumps(report, indent=2)
    assert report["checks"]["history_loaded"], json.dumps(report, indent=2)
    assert report["checks"]["header_controls"] == 1, report
    assert report["checks"]["more_button"], report
    assert report["checks"]["more_items"] == ["Thinking", "Full screen", "Settings", "Model", "Connection"], report
    assert report["checks"]["thinking_pressed"] == "true", report
    assert report["checks"]["menu_open"], report
    assert report["checks"].get("settings_open"), json.dumps(report, indent=2)
    assert report["checks"]["connection_open"], report
    assert report["checks"]["only_get"], report
    assert report["errors"] == [], report
    assert report["checks"]["route_changed"], report
    assert report["checks"]["route_changed_with_settings"], report
    assert report["checks"]["settings_drawers_after"] == 0, report
    assert report["checks"]["route_changed_with_connection"], report
    assert report["checks"]["open_drawers_after"] == 0, report
    assert report["checks"]["menus_after"] == 0, report
    assert report["checks"]["title_attribute"] == report["checks"]["title"], report

BOSS_LABELS_SCENARIO_JS = SCENARIO_JS.split("async function scenario()", 1)[0] + r"""
const assert = require("node:assert/strict");
const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
const page = ids.get("page");
globalThis.matchMedia = win.matchMedia = (q) => ({ matches: q === "(min-width: 900px) and (pointer: fine)", media: q,
  addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
payloads["/api/svc/chat/history"].messages = [
  { uuid: "u-1", sender: "user", blocks: [{ type: "text", text: "hello boss" }] },
  { uuid: "a-1", sender: "assistant", blocks: [{ type: "text", text: "reply from the assistant" }] },
];
const tail = payloads["/api/svc/chat/tail"];
Object.assign(tail, { busy: true, live: { blocks: [{ type: "text", text: "streaming text" }] } });
const rows = () => nodes(page).filter((el) => String(el.className).includes("chat-message") && el.tagName === "ARTICLE");
const meta = (el) => el.children.find((c) => c.className === "chat-message-meta")?.textContent;

(async () => {
  await tick(); await tick();
  const assistant = rows().find((el) => el.textContent.includes("reply from the assistant"));
  assert.ok(assistant, "assistant message rendered");
  assert.ok(meta(assistant).startsWith("Boss"), meta(assistant));
  const live = nodes(page).find((el) => el.className === "chat-live");
  assert.ok(live && !live.hidden, "live stream visible while busy");
  const liveMeta = nodes(live).find((el) => el.className === "chat-message-meta");
  assert.equal(liveMeta.textContent, "Boss · replying");
  const text = [...nodes(page), ids.get("page-purpose")].map((el) => el.textContent || "").join("\n");
  assert.ok(!text.includes("Claude"), "no Claude anywhere in the chat UI");
  assert.ok(text.includes("Read and continue Boss conversations."), "tab purpose names Boss");
  const ta = nodes(page).find((el) => el.tagName === "TEXTAREA");
  assert.equal(ta.getAttribute("placeholder"), "Message Boss…");
  assert.equal(ta.getAttribute("aria-label"), "Message Boss");
  process.stdout.write("boss label scenarios passed", () => process.exit(0));
})().catch((error) => { console.error(error.stack); process.exit(1); });
"""

@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_chat_boss_labels() -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), CHATJS_PATH=str(STATIC / "tabs" / "chat.js"))
    result = subprocess.run(["node", "-e", DOM_SHIM + BOSS_LABELS_SCENARIO_JS], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "boss label scenarios passed" in result.stdout

TURN_FOOTER_SCENARIO_JS = SCENARIO_JS.split("async function scenario()", 1)[0] + r"""
const assert = require("node:assert/strict");
const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
const page = ids.get("page");
globalThis.matchMedia = win.matchMedia = (q) => ({ matches: q === "(min-width: 900px) and (pointer: fine)", media: q,
  addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
const tail = payloads["/api/svc/chat/tail"];
Object.assign(tail, { busy: true });
const poll = async () => { fire("document", "visibilitychange"); await tick(); };

(async () => {
  await tick(); await tick();
  Object.assign(tail, { busy: false, result: { duration_ms: 90000, num_turns: 3, total_cost_usd: 0.0000 } });
  await poll();
  const footer = nodes(page).find((el) => el.className === "chat-turn-footer");
  assert.ok(footer && !footer.hidden, "turn footer shown after the turn ends");
  const text = [footer, ...nodes(footer)].map((el) => el.textContent || "").join(" ");
  assert.ok(text.includes("Done"), text);
  assert.ok(text.includes(V2.fmt.dur(90)), "duration rendered: " + text);
  assert.ok(text.includes("3 turns"), text);
  assert.ok(!text.includes("$"), "no dollar cost: " + text);
  assert.ok(!text.includes("0.0000"), "no cost number: " + text);
  process.stdout.write("turn footer scenarios passed", () => process.exit(0));
})().catch((error) => { console.error(error.stack); process.exit(1); });
"""

@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_chat_turn_footer_without_cost() -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), CHATJS_PATH=str(STATIC / "tabs" / "chat.js"))
    result = subprocess.run(["node", "-e", DOM_SHIM + TURN_FOOTER_SCENARIO_JS], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "turn footer scenarios passed" in result.stdout

PENDING_NAV_SCENARIO_JS = SCENARIO_JS.split("async function scenario()", 1)[0] + r"""
const assert = require("node:assert/strict");
const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
const page = ids.get("page");
globalThis.matchMedia = win.matchMedia = (q) => ({ matches: q === "(min-width: 900px) and (pointer: fine)", media: q,
  addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
const originalFetch = globalThis.fetch;
globalThis.fetch = async (url, options = {}) => {
  if ((options.method || "GET") === "GET") return originalFetch(url, options);
  const body = JSON.parse(options.body);
  if (url.endsWith("/steer")) {
    const steered = body.prompt === "soft steer bubble";
    return { ok: true, status: 200, text: async () => JSON.stringify(steered
      ? { status: "ok", steered: true, input_seq: 1, input_pid: 111 }
      : { status: "ok", steered: false, queued: true, queued_id: "q-nav" }) };
  }
  throw new Error("Unexpected POST " + url);
};
payloads["/api/svc/chat/sessions"].sessions[0].busy = true;
const tail = payloads["/api/svc/chat/tail"];
Object.assign(tail, { busy: true, inputs_sent: 1, inputs_acked: 0, input_pid: 111, followup_inputs: [] });
const composer = () => nodes(page).find((el) => el.tagName === "TEXTAREA");
const rows = () => nodes(page).filter((el) => String(el.className).includes("chat-message") && el.tagName === "ARTICLE");
const rowsWith = (text) => rows().filter((el) => el.textContent.includes(text));
const meta = (text) => rowsWith(text)[0]?.children.find((c) => c.className === "chat-message-meta")?.textContent;
const steer = async (text) => {
  const ta = composer(); ta.value = text; ta.dispatchEvent({ type: "input" });
  ta.dispatchEvent({ type: "keydown", key: "Enter", shiftKey: false, altKey: true }); await tick();
};

(async () => {
  await tick();
  await steer("soft steer bubble");
  assert.equal(rowsWith("soft steer bubble").length, 1, "steer bubble shown");
  await steer("queued followup bubble");
  assert.equal(rowsWith("queued followup bubble").length, 1, "followup bubble shown");
  assert.ok(meta("queued followup bubble").includes("queued — sends when this turn ends"), meta("queued followup bubble"));
  win.location.hash = "#/overview"; fire("window", "hashchange");
  win.location.hash = "#/chat?s=session-1"; fire("window", "hashchange");
  await tick(); await tick();
  assert.equal(rowsWith("soft steer bubble").length, 1, "steer bubble survives page switch");
  assert.equal(rowsWith("queued followup bubble").length, 1, "followup bubble survives page switch");
  assert.ok(meta("soft steer bubble").includes("queued — delivered at next tool step"), meta("soft steer bubble"));
  assert.ok(meta("queued followup bubble").includes("queued — sends when this turn ends"), meta("queued followup bubble"));
  process.stdout.write("pending navigation scenarios passed", () => process.exit(0));
})().catch((error) => { console.error(error.stack); process.exit(1); });
"""

@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_chat_pending_survives_page_switch() -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), CHATJS_PATH=str(STATIC / "tabs" / "chat.js"))
    result = subprocess.run(["node", "-e", DOM_SHIM + PENDING_NAV_SCENARIO_JS], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "pending navigation scenarios passed" in result.stdout

PENDING_HYDRATE_SCENARIO_JS = SCENARIO_JS.split("async function scenario()", 1)[0] + r"""
const assert = require("node:assert/strict");
const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
const page = ids.get("page");
globalThis.matchMedia = win.matchMedia = (q) => ({ matches: q === "(min-width: 900px) and (pointer: fine)", media: q,
  addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} });
const tail = payloads["/api/svc/chat/tail"];
Object.assign(tail, {
  busy: true, inputs_sent: 2, inputs_acked: 0, input_pid: 111,
  followup_inputs: [{ id: "q-hy", status: "queued", input_pid: null, input_seq: null }],
  pending_inputs: [
    { kind: "steer", prompt: "hydrated steer ask", input_pid: 111, input_seq: 2, interrupted: false },
    { kind: "followup", id: "q-hy", prompt: "hydrated followup ask", status: "queued", input_pid: null, input_seq: null },
  ],
});
const rows = () => nodes(page).filter((el) => String(el.className).includes("chat-message") && el.tagName === "ARTICLE");
const rowsWith = (text) => rows().filter((el) => el.textContent.includes(text));
const meta = (text) => rowsWith(text)[0]?.children.find((c) => c.className === "chat-message-meta")?.textContent;
const poll = async () => { fire("document", "visibilitychange"); await tick(); };

(async () => {
  await tick(); await tick();
  assert.equal(rowsWith("hydrated steer ask").length, 1, "one steer bubble from pending_inputs");
  assert.equal(rowsWith("hydrated followup ask").length, 1, "one followup bubble from pending_inputs");
  assert.ok(meta("hydrated steer ask").includes("queued — delivered at next tool step"), meta("hydrated steer ask"));
  assert.ok(meta("hydrated followup ask").includes("queued — sends when this turn ends"), meta("hydrated followup ask"));
  await poll();
  assert.equal(rowsWith("hydrated steer ask").length, 1, "no duplicate steer bubble on later polls");
  assert.equal(rowsWith("hydrated followup ask").length, 1, "no duplicate followup bubble on later polls");
  tail.messages = [{ uuid: "u-hy", sender: "user", blocks: [{ type: "text", text: "hydrated steer ask" }] }];
  tail.end = 5;
  await poll();
  assert.equal(rowsWith("hydrated steer ask").length, 1, "transcript echo adopts the steer bubble");
  assert.ok(!rowsWith("hydrated steer ask")[0].className.includes("chat-pending"), "echo row, not a bubble");
  assert.equal(rowsWith("hydrated followup ask").length, 1, "followup bubble not re-hydrated");
  process.stdout.write("pending hydrate scenarios passed", () => process.exit(0));
})().catch((error) => { console.error(error.stack); process.exit(1); });
"""

@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_chat_hydrates_pending_from_tail() -> None:
    env = dict(os.environ, APPJS_PATH=str(STATIC / "app.js"), CHATJS_PATH=str(STATIC / "tabs" / "chat.js"))
    result = subprocess.run(["node", "-e", DOM_SHIM + PENDING_HYDRATE_SCENARIO_JS], capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr or result.stdout
    assert "pending hydrate scenarios passed" in result.stdout

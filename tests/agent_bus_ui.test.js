"use strict";
// Real shell + tabs; the only double is the same-origin JSON backend. No live dashboard.
// NODE_PATH=/tmp/santa-pw/node_modules node --test tests/agent_bus_ui.test.js
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
let chromium;
try { ({ chromium } = require("playwright")); }
catch { try { ({ chromium } = require("/tmp/santa-pw/node_modules/playwright")); } catch { /* explicit skip below */ } }
const ROOT = path.resolve(__dirname, "../dashboard/v2/static");
const LOG = process.env.AGENT_BUS_UI_LOG;
const now = 1792581000;
const sessions = [
  { address: "peer/local", host: "peer", session_id: "local", name: "Owner conversation", role: "human", origin: "chat", state: "idle", project: "SantaClaude", started_at: now - 600, last_seen: now, dashboard_url: "https://peer.example.test/", last_activity: "Reviewing delivery" },
  { address: "peer/boss", host: "peer", session_id: "boss", name: "Mail coordinator", role: "boss", origin: "hook", state: "waiting_on_user", project: "SantaClaude", started_at: now - 300, last_seen: now, last_activity: "Needs approval" },
  { address: "master/worker", host: "master", session_id: "worker", name: "Verify worker", renamed_from: ["Previous worker"], role: "worker", origin: "pipeline", state: "busy", project: "SantaClaude", parent: "master/pipeline", cwd: "/projects/" + "long-unbroken-path".repeat(30), started_at: now - 100, last_seen: now, dashboard_url: "https://master.example.test/", last_activity: "Running tests" },
  { address: "master/boss", host: "master", session_id: "boss", name: "Master coordinator", renamed_from: ["Previous coordinator"], role: "boss", origin: "hook", state: "busy", project: "SantaClaude", started_at: now - 500, last_seen: now, dashboard_url: "https://master.example.test/", last_activity: "Coordinating verification" },
  { address: "master/owner", host: "master", session_id: "owner", name: "Master owner chat", role: "human", origin: "chat", state: "idle", project: "SantaClaude", started_at: now - 450, last_seen: now - 5, dashboard_url: "https://master.example.test/", last_activity: "Reading results" },
  { address: "master/mail-opened", host: "master", session_id: "mail-opened", name: "Mail-opened review", role: "human", origin: "mail", state: "waiting_on_user", project: "SantaClaude", started_at: now - 120, last_seen: now - 2, dashboard_url: "https://master.example.test/", last_activity: "Opened from letter:request" },
  { address: "master/pipeline", host: "master", session_id: "pipeline", name: "Verify pipeline", role: "pipeline", origin: "pipeline", state: "busy", project: "SantaClaude", parent: "master/boss", started_at: now - 200, last_seen: now, last_activity: "Stage 2 of 3" },
  { address: "master/subagent", host: "master", session_id: "subagent", name: "Lint subagent", role: "subagent", origin: "hook", state: "busy", project: "SantaClaude", parent: "master/boss", started_at: now - 90, last_seen: now, last_activity: "Linting" },
  { address: "peer/pipeline", host: "peer", session_id: "pipeline", name: "Local pipeline", role: "pipeline", origin: "pipeline", state: "busy", project: "SantaClaude", parent: "peer/boss", started_at: now - 250, last_seen: now, last_activity: "Stage 1 of 2" },
  { address: "peer/worker", host: "peer", session_id: "worker", name: "Local pipeline worker", role: "worker", origin: "pipeline", state: "busy", project: "SantaClaude", parent: "peer/pipeline", started_at: now - 200, last_seen: now, last_activity: "Editing files" },
  { address: "peer/subagent", host: "peer", session_id: "subagent", name: "Local subagent", role: "subagent", origin: "hook", state: "idle", project: "SantaClaude", parent: "peer/boss", started_at: now - 150, last_seen: now - 3, last_activity: "Searching code" },
  { address: "master/ended", host: "master", session_id: "ended", name: "Finished worker", role: "worker", origin: "hook", state: "ended", project: "Other", started_at: now - 1000, last_seen: now - 200, ended_at: now - 200 },
  { address: "master/no-heartbeat", host: "master", session_id: "no-heartbeat", name: "No heartbeat worker", role: "worker", origin: "hook", project: "Other", started_at: now - 1000 },
  { address: "peer/mail-local", host: "peer", session_id: "mail-local", name: "Local mail review", role: "human", origin: "mail", state: "idle", project: "SantaClaude", started_at: now - 80, last_seen: now - 1, last_activity: "Opened from letter:request" },
  { address: "peer/chat-boss", host: "peer", session_id: "chat-boss", name: "Local chat boss", role: "boss", origin: "chat", state: "idle", project: "SantaClaude", started_at: now - 70, last_seen: now - 1, last_activity: "Chatting" },
  { address: "peer/cli", host: "peer", session_id: "cli", name: "Local terminal session", role: "human", origin: "cli", state: "busy", project: "SantaClaude", started_at: now - 60, last_seen: now, last_activity: "Typing in terminal" },
];
// Chat authority is membership in /api/svc/chat/sessions, never registry origin/role: a registry row is listed only when it is
// on the local host AND its session_id is a supplied local chat. Directory-only rows (even origin chat/mail), remote rows,
// local hook/CLI terminals and local swarm live in Agents only. The default fixture supplies just the "local" chat.
const DEFAULT_CHATS = [{ session_id: "local" }];
const chatVisible = (row, host, chats = DEFAULT_CHATS) => row.host === host && chats.some((chat) => chat.session_id === row.session_id);
const chatRows = (ids) => ids.map((id) => ({ session_id: id, title: id, cwd: "/projects/SantaClaude", project: "SantaClaude", updated: now, busy: false }));
const summary = { thread: "letter:request", status: "needs_human", from: "peer/boss", to: "host:master", project: "SantaClaude", subject: "Verify the cross-host handoff", opened_session: "master/worker", updated_at: now + 5, count: 4, unread: 2, revision: 14, receipt_state: "queued", offline_since: now - 400 };
const nextPromptMessage = { id: "next-prompt", thread: summary.thread, from: "master/worker", to: "peer/boss", kind: "done", text: "Waiting in the recipient CLI.", created_at: now + 6, receipts: [{ recipient: "peer/boss", state: "held", reason: "idle_cli_session" }] };
const messages = [
  { id: "request", thread: summary.thread, from: "peer/boss", from_role: "boss", to: "master/worker", kind: "request", subject: summary.subject, project: "SantaClaude", text: "Verify this branch without deployment.", created_at: now, receipts: [{ recipient: "master/worker", state: "delivered" }, { recipient: "master/checker", state: "read" }], revision: 1 },
  { id: "started", thread: summary.thread, from: "master/worker", from_role: "worker", to: "peer/boss", kind: "started", text: "Verification started", created_at: now + 2, revision: 1, receipts: [{ recipient: "peer/boss", state: "accepted", offline: false, offline_since: null }, { recipient: "peer/observer", state: "queued", offline: false, offline_since: null }] },
  { id: "progress", thread: summary.thread, from: "master/worker", from_role: "worker", to: "peer/boss", kind: "progress", text: "Latest milestone after fourteen updates.", created_at: now + 3, updated_at: now + 4, revision: 14, changelog: [{ at: now + 4, kind: "progress", summary: "Latest milestone" }], receipts: [{ recipient: "peer/boss", state: "queued", offline: true, offline_since: now - 400, at: now + 4 }] },
  { id: "done", thread: summary.thread, from: "master/worker", from_role: "worker", to: "peer/boss", kind: "done", text: "Verified. <img src=x onerror=alert(1)> " + "unbroken".repeat(50), created_at: now + 5, revision: 1, refs: { branch: "feat/fixture", sha: "abc123", paths: ["/" + "path".repeat(100)], url: "javascript:alert(1)" }, receipts: [{ recipient: "peer/boss", state: "held", reason: "thread_cap" }, { recipient: "peer/old", state: "refused", reason: "unknown_target" }] },
];
const events = [
  { id: "turn-start", thread: summary.thread, type: "peer", name: "turn_started", from: "master/worker", at: now + 1, text: "" },
  { id: "turn-end", thread: summary.thread, type: "peer", name: "turn_ended", from: "master/worker", at: now + 6, text: "Tests passed; result ready for human review. " + "Detailed recap. ".repeat(30) },
  { id: "cap", thread: summary.thread, type: "system", name: "thread_cap", from: "", text: "Spawn budget exhausted", at: now + 7 },
];
async function fixture(browser, options = {}) {
  const directory = options.sessions || sessions;
  const mobile = options.mobile !== false;
  const context = await browser.newContext({ viewport: { width: options.width || 390, height: options.height || 844 }, reducedMotion: "reduce", isMobile: mobile, hasTouch: mobile });
  const page = await context.newPage();
  page.setDefaultTimeout(5000);
  const errors = [], calls = [], posts = [];
  page.on("pageerror", (error) => errors.push(error.message));
  let busMode = options.busMode || "online", threadStatus = options.threadStatus || "needs_human", release;
  // The PO only reports gone fields while the thread is recipient_gone (svc_agents nulls them otherwise).
  const threadSummary = () => ({ ...summary, ...(threadStatus === "recipient_gone" ? options.gone : {}), status: threadStatus });
  const gate = options.delayDirectory ? new Promise((resolve) => { release = resolve; }) : null;
  await page.route("**/*", async (route) => {
    const request = route.request(), url = new URL(request.url()), p = url.pathname;
    if (!p.startsWith("/api/")) {
      const file = path.join(ROOT, p === "/" ? "index.html" : p);
      if (!file.startsWith(ROOT + path.sep) || !fs.existsSync(file)) return route.fulfill({ status: 404 });
      return route.fulfill({ body: fs.readFileSync(file), contentType: file.endsWith(".js") ? "application/javascript" : file.endsWith(".css") ? "text/css" : "text/html" });
    }
    calls.push(p);
    if (request.method() === "POST") {
      const body = request.postDataJSON(); posts.push({ path: p, body });
      if (p.endsWith("/continue")) threadStatus = "in_progress";
      if (p.endsWith("/close")) threadStatus = "closed";
      if (p.endsWith("/reopen")) threadStatus = "requested";
      return route.fulfill({ json: { ok: true, id: "new", thread: summary.thread, queued: true } });
    }
    if (p.startsWith("/api/agents/")) {
      if (p.endsWith("/sessions") && gate) await gate;
      if (busMode === "off") return route.fulfill({ status: 503, json: { configured: false } });
      if (busMode === "error") return route.fulfill({ status: 503, json: { error: "post office unavailable" } });
      if (busMode === "missing") return route.fulfill({ status: 404, json: { error: "not found" } });
      const stale = busMode === "stale";
      const data = p.endsWith("/status") ? { configured: true, enabled: true, human_kinds: { new: ["request"], reply: ["answer", "directive"] }, ...(options.statusHostAbsent ? {} : { host: options.host || "peer" }), po_reachable: !stale } :
        p.endsWith("/sessions") ? { sessions: options.empty ? [] : directory, stale } :
        p.endsWith("/threads") ? { threads: options.empty ? [] : [threadSummary()], stale } :
        p.endsWith("/thread") ? { thread: threadSummary(), messages: [...messages, ...(options.extraMessages || []), nextPromptMessage].reverse(), events: [...events].reverse(), stale } :
        p.endsWith("/session") ? { ...directory.find((s) => s.address === url.searchParams.get("address")), children: directory.filter((s) => s.parent === url.searchParams.get("address")), messages, events, stale } : {};
      return route.fulfill({ json: data });
    }
    const chat = { session_id: "local", title: "Owner conversation", cwd: "/projects/SantaClaude", project: "SantaClaude", updated: now, busy: false };
    // No alias migration in this fixture: history/tail must answer for the requested chat.
    // Returning "local" redirects the real UI and makes its click hash only transient.
    const selected = (options.chats || [chat]).find(c => c.session_id === url.searchParams.get("session_id")) || chat;
    const data = p === "/api/svc/chat/sessions" ? { sessions: options.chats || [chat] } :
      p.endsWith("/history") ? { ...selected, messages: [], end: 0 } :
      p.endsWith("/tail") ? { session_id: selected.session_id, messages: [], busy: false } :
      p.endsWith("/overview") ? { projects: [], permission_modes: ["bypassPermissions"] } :
      p.endsWith("/hierarchy") ? { projects: [] } : { workers: [] };
    return route.fulfill({ json: data });
  });
  return { page, context, errors, calls, posts, release, setMode(mode) { busMode = mode; }, setStatus(value) { threadStatus = value; } };
}
async function fits(page, name) {
  const [scroll, width] = await page.evaluate(() => [document.documentElement.scrollWidth, innerWidth]);
  assert.ok(scroll <= width, name + " overflows: scrollWidth " + scroll + " > " + width);
}
// Every listed Chat row is a real chat: its href selects ?s=<session_id>, never a read-only ?agent= registry drawer.
async function chatLinksAreChats(page, name) {
  const hrefs = await page.locator(".chat-session-link").evaluateAll((els) => els.map((el) => el.getAttribute("href")));
  assert.ok(hrefs.length, name + " lists at least one chat");
  for (const href of hrefs) assert.match(href, /^#\/chat\?s=[^&?#]+$/, name + " row href " + href);
  assert.equal(await page.locator(".v2-drawer").count(), 0, name + " has no read-only drawer");
}
// Every rendered chat row (title, sub, meta) stays inside the viewport and its own sidebar horizontally.
async function chatRowsFit(page, name) {
  const bad = await page.evaluate(() => {
    const side = document.querySelector(".chat-sidebar").getBoundingClientRect(), out = [];
    for (const el of document.querySelectorAll(".chat-session-link, .chat-session-link *")) {
      const r = el.getBoundingClientRect();
      if (!r.width) continue;
      if (r.left < Math.max(0, side.left) - 0.5 || r.right > Math.min(innerWidth, side.right) + 0.5) out.push(el.className + " " + Math.round(r.left) + ".." + Math.round(r.right));
    }
    return out;
  });
  assert.deepEqual(bad, [], name + " chat rows overflow");
}
async function screenshot(page, name) {
  if (!LOG) return;
  fs.mkdirSync(LOG, { recursive: true });
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await page.screenshot({ path: path.join(LOG, name + ".png"), fullPage: false });
}
test("R8 Chat lists only local registry rows authorized by chat sessions; Agents keeps every host, role and origin", { skip: !chromium && "Playwright unavailable", timeout: 180000 }, async () => {
  const browser = await chromium.launch({ headless: true, ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {}) });
  let current;
  const retain = async () => {
    if (!current) return "no active browser fixture";
    const { f, host, width } = current;
    const dir = fs.mkdtempSync(path.join(require("node:os").tmpdir(), "agent-bus-ui-failure-"));
    const state = { host, width, url: f.page.url(), calls: f.calls, errors: f.errors };
    fs.writeFileSync(path.join(dir, "state.json"), JSON.stringify(state, null, 2));
    fs.writeFileSync(path.join(dir, "page.html"), await f.page.content());
    return `retained ${dir}: ${JSON.stringify(state)}`;
  };
  try {
    for (const host of ["peer", "master"]) for (const width of [390, 1280]) {
      // Per host: a chat-backed mail row with worker metadata, and a chat-backed row whose registry metadata is a stale hook worker.
      const directory = [...sessions, ...["peer", "master"].flatMap((h) => [
        { ...sessions[6], address: h + "/mail-mixed", host: h, session_id: "mail-mixed", name: "Mail with worker metadata", role: "worker", origin: "mail" },
        { ...sessions[6], address: h + "/stale-hook", host: h, session_id: "stale-hook", name: "Chat with stale hook metadata", role: "worker", origin: "hook", parent: undefined },
      ])];
      // Local swarm/CLI/boss ids are deliberately absent from chats; local/mail-local/chat-boss are directory-only chat/mail.
      const chats = chatRows(["owner-only", "mail-mixed", "stale-hook"]);
      const desktop = width === 1280;
      const f = await fixture(browser, { host, width, height: desktop ? 800 : 844, mobile: !desktop, sessions: directory, chats }), p = f.page;
      current = { f, host, width };
      await p.goto("http://agents.test/#/chat");
      const row = (address) => p.locator('.chat-session-link[data-address="' + address + '"]');
      await row(host + "/mail-mixed").waitFor({ state: "attached" }); // only present once the directory merged
      for (const s of directory.filter((s) => s.state !== "ended")) {
        assert.equal(await row(s.address).count(), chatVisible(s, host, chats) ? 1 : 0,
          s.address + " (" + s.role + "/" + s.origin + ") " + (chatVisible(s, host, chats) ? "visible once" : "hidden") + " in Chat on " + host);
      }
      assert.equal(await row(host + "/stale-hook").count(), 1, "chat membership wins over stale hook/worker metadata on " + host);
      if (host === "peer") for (const id of ["local", "mail-local", "chat-boss"]) assert.equal(await row("peer/" + id).count(), 0, "directory-only peer/" + id + " hidden");
      // Unregistered local chats still appear once through the local fallback.
      const registered = new Set(directory.filter((s) => s.host === host).map((s) => s.session_id));
      const fallback = chats.filter((c) => !registered.has(c.session_id)).map((c) => host + "/" + c.session_id);
      assert.deepEqual(fallback, [host + "/owner-only"]);
      for (const address of fallback) assert.equal(await row(address).count(), 1, address + " fallback preserved");
      assert.equal(await p.locator(".chat-session-link").count(), directory.filter((s) => chatVisible(s, host, chats)).length + fallback.length, "no extra chat rows on " + host);
      await chatLinksAreChats(p, "R8 " + host + " " + width);
      if (!desktop) {
        await p.locator(".chat-list-toggle").click();
        await p.waitForFunction(() => { const s = document.querySelector(".chat-sidebar"); return s.getBoundingClientRect().x >= 0 && !s.inert; });
      }
      await row(host + "/mail-mixed").waitFor({ state: "visible" });
      await fits(p, "chat list " + width); await chatRowsFit(p, "chat list " + width);
      if (host === "peer") { await p.waitForTimeout(250); await screenshot(p, desktop ? "chat-list-desktop-1280x800" : "chat-list-phone-390x844"); }
      // Selecting the stale-metadata row opens the chat itself, not a registry drawer.
      // Wait for history to be applied and tail requested for the selected chat,
      // not the transient click hash before an async history response can redirect it.
      const selectedTail = p.waitForRequest(request => {
        const url = new URL(request.url());
        return url.pathname.endsWith("/tail") && url.searchParams.get("session_id") === "stale-hook";
      });
      await Promise.all([selectedTail, row(host + "/stale-hook").click()]);
      await p.waitForFunction(() => location.hash.includes("s=stale-hook"));
      assert.equal(new URL(p.url()).hash.includes("agent="), false, "no agent param after selecting a chat row");
      assert.equal(await p.locator(".v2-drawer").count(), 0, "stale-hook row opens no read-only drawer");
      // Swarm internals and remote sessions stay navigable in Agents: every non-ended row, every host.
      await p.goto("http://agents.test/#/agents");
      for (const s of directory.filter((s) => s.state !== "ended")) await p.locator('.agents-list .agents-session-row[data-address="' + s.address + '"]').waitFor({ state: "attached" });
      for (const h of ["peer", "master"]) {
        await p.goto("http://agents.test/#/agents?session=" + encodeURIComponent(h + "/boss"));
        const child = p.locator('.agents-detail-pane .agents-session-row[data-address="' + h + '/pipeline"]');
        await child.waitFor();
        assert.equal(await p.locator('.agents-detail-pane .agents-session-row[data-address="' + h + '/subagent"]').count(), 1);
        await child.click();
        const worker = p.locator('.agents-detail-pane .agents-session-row[data-address="' + h + '/worker"]');
        await worker.waitFor(); await worker.click();
        await p.locator(".agents-detail-pane h2").getByText(h === "peer" ? "Local pipeline worker" : "Verify worker", { exact: true }).waitFor();
        await fits(p, "agents child nav " + h);
      }
      assert.deepEqual(f.errors, []);
      if (process.env.SANTA_TEST_KEEP === "1") console.error(await retain());
      await f.context.close(); current = null;
    }
  } catch (error) {
    let diagnostic;
    try { diagnostic = await retain(); }
    catch (diagnosticError) { diagnostic = "retention failed: " + diagnosticError.message; }
    // Playwright errors cache their stack; mutating message alone hides the retained path.
    throw new Error(error.message + "\n" + diagnostic, { cause: error });
  } finally { await browser.close(); }
});
test("row labels omit repeated and implied parts across real UI surfaces", { skip: !chromium && "Playwright unavailable", timeout: 120000 }, async () => {
  const browser = await chromium.launch({ headless: true, ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {}) });
  const cases = [
    ["pipeline", "pipeline", "busy pipeline"], ["worker", "pipeline", "busy worker"],
    ["human", "chat", "busy human"], ["boss", "mail", "busy boss mail"],
    ["boss", "hook", "busy boss hook"], ["subagent", "hook", "busy subagent hook"],
    ["Pipeline", "PIPELINE", "busy Pipeline"], ["busy", "BUSY", "busy"],
  ];
  const directory = cases.map(([role, origin], i) => ({ ...sessions[0], address: "peer/label-" + i, session_id: "label-" + i, name: "Label " + i, role, origin, state: "busy" }));
  directory.push({ ...sessions[1], name: "BOSS" });
  // Chat-backed label cases are supplied explicitly; swarm cases and the BOSS row stay directory-only.
  const chats = chatRows(cases.map((c, i) => ["pipeline", "worker", "subagent"].includes(c[0].toLowerCase()) ? null : "label-" + i).filter(Boolean));
  try {
    const f = await fixture(browser, { sessions: directory, chats }), p = f.page;
    const metaText = (locator) => locator.evaluate((el) => [...el.children].map((part) => (part.querySelector(".glyph + span") || part).textContent.trim()).join(" "));
    for (const route of ["#/agents", "#/chat"]) {
      await p.goto("http://agents.test/" + route);
      if (route === "#/chat") await p.locator(".chat-list-toggle").click();
      for (let i = 0; i < cases.length; i++) {
        const row = p.locator('[data-address="peer/label-' + i + '"]');
        if (route === "#/chat" && !chatVisible(directory[i], "peer", chats)) {
          assert.equal(await row.count(), 0, "Chat omits non-chattable " + cases[i].slice(0, 2)); continue;
        }
        await row.waitFor();
        assert.equal(await metaText(row.locator(".agents-meta").first()), cases[i][2], route + " " + cases[i].slice(0, 2));
        assert.ok(await row.locator('.v2-status .glyph[aria-hidden="true"]').count(), "status retains its dot");
      }
      if (route === "#/chat") {
        assert.equal(await p.locator('.chat-session-link[data-address="peer/boss"]').count(), 0, "directory-only BOSS hidden from Chat");
        await chatLinksAreChats(p, "labels chat");
      }
      await fits(p, route);
      if (route === "#/chat") await screenshot(p, "chat-list-labels");
    }
    for (let i = 0; i < cases.length; i++) {
      await p.goto("http://agents.test/#/agents?session=peer%2Flabel-" + i);
      const meta = p.locator(".agents-session-detail > .agents-meta");
      await meta.waitFor();
      assert.equal(await metaText(meta), cases[i][2], "session detail");
      await fits(p, "session detail");
    }
    await p.goto("http://agents.test/#/agents?mode=threads&thread=letter%3Arequest");
    const sender = p.locator('[data-letter="request"] > .agents-meta > span').nth(1);
    await sender.waitFor();
    assert.equal(await sender.textContent(), "peer · boss");
    await fits(p, "thread"); await screenshot(p, "thread-labels");
    assert.deepEqual(f.errors, []);
  } finally { await browser.close(); }
});
test("agent bus real UI: directory, letters, actions, stale/off and chat fast path", { skip: !chromium && "Playwright unavailable; install as documented in dashboard_v2_chat_layout.js", timeout: 120000 }, async () => {
  const browser = await chromium.launch({ headless: true, ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {}) });
  try {
    const f = await fixture(browser); const p = f.page;
    await p.goto("http://agents.test/#/agents");
    await p.locator('.agents-host[data-host="master"]').waitFor();
    assert.deepEqual(await p.locator(".agents-host > h2").allTextContents(), ["master", "peer"]);
    for (const text of ["busy", "idle", "waiting on user", "no heartbeat"]) assert.ok((await p.locator(".agents-list").innerText()).includes(text));
    assert.equal(await p.getByText("Finished worker", { exact: true }).count(), 0);
    await fits(p, "directory"); await screenshot(p, "directory");
    await p.evaluate(() => { Object.defineProperty(document, 'hidden', { configurable: true, get: () => true }); document.dispatchEvent(new Event('visibilitychange')); });
    const callsBeforeHidden = f.calls.filter((call) => call.startsWith('/api/agents/')).length;
    await p.waitForTimeout(5500);
    assert.equal(f.calls.filter((call) => call.startsWith('/api/agents/')).length, callsBeforeHidden, 'hidden page does not poll bus');
    await p.evaluate(() => { Object.defineProperty(document, 'hidden', { configurable: true, get: () => false }); document.dispatchEvent(new Event('visibilitychange')); });
    for (const scheme of ['light', 'dark']) {
      await p.emulateMedia({ colorScheme: scheme });
      const contrast = await p.evaluate(() => {
        const el = document.querySelector('.agents-session-row');
        const luminance = (color) => color.match(/\d+/g).slice(0, 3).map(Number).map(v => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }).reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
        const s = getComputedStyle(el), a = luminance(s.color), b = luminance(s.backgroundColor);
        return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
      });
      assert.ok(contrast >= 4.5, scheme + ' row text contrast');
    }
    await p.emulateMedia({ colorScheme: 'light' });
    await p.locator(".agents-filters summary").click();
    await p.getByLabel("Show ended").check();
    await p.getByText("Finished worker", { exact: true }).waitFor();
    await p.getByLabel("Filter host", { exact: true }).selectOption("master");
    assert.equal(await p.locator('.agents-host[data-host="peer"]').count(), 0);
    await p.getByLabel("Filter role", { exact: true }).selectOption("boss");
    await p.locator('[data-address="master/boss"]').waitFor(); // remote boss is a real master row in the Agents tab
    await p.getByLabel("Filter state", { exact: true }).selectOption("idle");
    await p.getByText("No matching sessions").waitFor();
    await p.getByRole("button", { name: "Clear filters", exact: true }).first().click();
    await p.locator('[data-address="master/worker"]').click();
    await p.getByText("Renamed from Previous worker").waitFor();
    assert.ok(await p.getByRole("link", { name: "Open on master dashboard" }).isVisible());
    await fits(p, "session detail"); await screenshot(p, "session-detail");
    await p.getByRole("button", { name: "Watch peer", exact: true }).click();
    await p.getByText("Watching peer as dashboard-human", { exact: true }).waitFor();
    await p.getByRole("button", { name: "Unwatch peer", exact: true }).click();
    await p.getByText("Peer unwatched for dashboard-human", { exact: true }).waitFor();
    assert.deepEqual(f.posts.filter((post) => /\/(unwatch|watch)$/.test(post.path)), [
      { path: "/api/agents/watch", body: { address: "master/worker" } },
      { path: "/api/agents/unwatch", body: { address: "master/worker" } },
    ]);
    assert.equal(await p.locator('.agents-list-pane').isVisible(), false);
    await p.getByRole("link", { name: "Back to directory" }).click();
    await p.getByRole("link", { name: "Threads", exact: true }).click();
    // Offline queued contract: state `queued` + `offline_since` renders exactly this text, everywhere a receipt is shown.
    const offlineText = await p.evaluate((ts) => "queued (recipient offline since " + V2.fmt.abs(ts) + ")", now - 400);
    await p.locator(".agents-thread-row").waitFor();
    const chipTexts = (selector) => p.locator(selector + " .v2-status span:not(.glyph)").allTextContents();
    assert.deepEqual((await chipTexts(".agents-thread-row")).filter((t) => t.startsWith("queued")), [offlineText], "thread row chip");
    assert.equal(await p.locator(".agents-thread-row").innerText().then((t) => t.includes("queued offline")), false, "no abbreviated offline chip");
    await p.locator(".agents-thread-row").click();
    await p.locator(".agents-letter").first().waitFor();
    assert.deepEqual(await p.locator(".agents-letter").evaluateAll((els) => els.map((el) => el.dataset.kind)), ["request", "started", "progress", "done", "done"]);
    const timeline = await p.locator(".agents-timeline").innerText();
    assert.ok(timeline.indexOf("request") < timeline.indexOf("delivered") && timeline.indexOf("delivered") < timeline.indexOf("turn started") && timeline.indexOf("turn started") < timeline.indexOf("progress"));
    for (const text of ["read", "accepted", "queued (recipient offline since", "waiting for next prompt", "Reason: idle_cli_session", "held", "Reason: thread_cap", "refused", "unknown_target", "updated 14x, last", "Spawn budget exhausted", "Recap · Tests passed"]) assert.ok(timeline.includes(text), text);
    assert.deepEqual((await chipTexts(".agents-receipt")).filter((t) => t.startsWith("queued")), ["queued", offlineText], "receipt chips: offline carries the time, online queued does not");
    assert.equal(await p.locator('.agents-receipt[data-state="queued"]').count(), 2);
    assert.equal(await p.locator(".agents-letter img, .agents-letter script, .agents-letter a[href^='javascript:']").count(), 0);
    await fits(p, "thread"); await screenshot(p, "thread");
    // Manual read sends the revisions this view rendered (progress was shown at revision 14), never a lookup at ack
    // time: a body replaced after the fetch stays unread at the post office.
    await p.getByRole("button", { name: "Mark read", exact: true }).click();
    await p.getByText("Marked read", { exact: true }).waitFor();
    const read = f.posts.find((post) => post.path.endsWith("/read"));
    assert.deepEqual([...read.body.ids].sort(), ["done", "next-prompt", "progress", "started"], "only letters to this host");
    assert.deepEqual(read.body.revisions, { done: 1, "next-prompt": 1, progress: 14, started: 1 });
    await p.getByRole("button", { name: "Continue", exact: true }).click();
    await p.getByRole("dialog").getByRole("button", { name: "Continue", exact: true }).click();
    await p.waitForFunction(() => document.querySelector(".agents-thread-detail").textContent.includes("in progress"));
    assert.deepEqual(f.posts.find((post) => post.path.endsWith("/continue")), { path: "/api/agents/threads/continue", body: { thread: summary.thread, by: "dashboard-human", confirmed_action: "continue" } });
    f.setStatus("waiting_for_human");
    await p.reload();
    await p.getByRole("button", { name: "Close thread", exact: true }).click();
    await p.getByRole("dialog").getByRole("button", { name: "Close thread", exact: true }).click();
    await p.waitForFunction(() => document.querySelector(".agents-thread-detail").textContent.includes("closed"));
    assert.deepEqual(f.posts.find((post) => post.path.endsWith("/close")), { path: "/api/agents/threads/close", body: { thread: summary.thread, by: "dashboard-human", confirmed_action: "close" } });
    await p.getByRole("button", { name: "Reply", exact: true }).click();
    assert.deepEqual(await p.locator(".agents-compose select option").allTextContents(), ["answer", "directive"]);
    await p.getByLabel("Letter kind").selectOption("directive");
    await p.getByLabel("Letter text", { exact: true }).fill("Human reply fixture");
    await p.getByRole("button", { name: "Send letter", exact: true }).click();
    await p.getByText("Queued — awaiting delivery receipts.", { exact: true }).first().waitFor();
    const sent = f.posts.find((post) => post.path.endsWith("/messages"));
    assert.equal(sent.body.thread, summary.thread); assert.equal(sent.body.from_session_id, undefined);
    assert.equal(sent.body.text, "Human reply fixture");
    assert.equal(sent.body.kind, "directive");
    assert.equal(sent.body.project, summary.project);
    assert.equal(sent.body.confirmed_action, "messages");
    await p.locator(".agents-compose").getByRole("button", { name: "Cancel" }).click();
    await p.getByRole("button", { name: "Write a letter", exact: true }).click();
    assert.deepEqual(await p.locator(".agents-compose select option").allTextContents(), ["request"]);
    await p.getByLabel("Letter text", { exact: true }).fill("new task");
    for (const target of ["host:master", "master/boss", "Master coordinator"]) {
      await p.getByLabel("Recipient", { exact: true }).fill(target);
      await p.getByLabel("Letter project").fill("   ");
      await p.getByRole("button", { name: "Send letter", exact: true }).click();
      assert.equal(await p.locator(".agents-compose .agents-feedback").textContent(), "Choose the project on the receiving host.");
      assert.equal(f.posts.filter(post => post.path.endsWith("/messages")).length, 1);
    }
    assert.deepEqual(f.errors, []);
    await f.context.close();

    for (const mode of ["stale", "off", "error"]) {
      const g = await fixture(browser, { busMode: mode });
      await g.page.goto("http://agents.test/#/agents");
      await g.page.locator(".agents-stale:visible").waitFor();
      assert.match(await g.page.locator(".agents-stale").first().innerText(), mode === "off" ? /Agent bus is off/ : /Bus offline.*Last update/);
      await fits(g.page, mode); assert.deepEqual(g.errors, []); await g.context.close();
    }
    const empty = await fixture(browser, { empty: true });
    await empty.page.goto("http://agents.test/#/agents"); await empty.page.getByText("No sessions yet", { exact: true }).waitFor(); await empty.context.close();

    const slow = await fixture(browser, { delayDirectory: true });
    await slow.page.goto("http://agents.test/#/chat?s=local");
    await slow.page.locator(".chat-session-link").waitFor({ state: "attached" });
    assert.equal(await slow.page.locator(".chat-session-link").count(), 1);
    assert.ok(slow.calls.includes("/api/svc/chat/history"), "local history proceeds while directory is pending");
    assert.ok(slow.calls.indexOf("/api/svc/chat/sessions") < slow.calls.indexOf("/api/agents/sessions"));
    slow.release();
    const sp = slow.page, link = (address) => sp.locator('.chat-session-link[data-address="' + address + '"]');
    await link("peer/local").waitFor({ state: "attached" }); // registry rows merged (local-only rows carry no data-address)
    // Default chats hold only "local": every other registry row, including directory-only local chat/mail, belongs in Agents.
    for (const s of sessions.filter((s) => s.state !== "ended")) assert.equal(await link(s.address).count(), chatVisible(s, "peer") ? 1 : 0,
      s.address + " (" + s.role + "/" + s.origin + ") " + (chatVisible(s, "peer") ? "visible once" : "excluded from chat list"));
    assert.equal(await sp.locator(".chat-session-link").count(), 1, "only peer/local");
    await chatLinksAreChats(sp, "main chat");
    await sp.locator(".chat-list-toggle").click();
    await sp.waitForFunction(() => {
      const e = document.querySelector('.chat-session-link[data-address="peer/local"]');
      const r = e.getBoundingClientRect();
      return r.x >= 0 && r.width > 0 && !document.querySelector('.chat-sidebar').inert;
    });
    await link("peer/local").waitFor({ state: "visible" });
    await sp.waitForTimeout(250); // Let the sheet's compositor layer paint before evidence capture.
    await fits(sp, "chat list"); await chatRowsFit(sp, "chat list"); await screenshot(sp, "chat-list");
    assert.deepEqual(slow.errors, []); await slow.context.close();

    // Agents tab detail is unchanged: remote boss children and its dashboard link are rendered.
    const agentsBoss = await fixture(browser, { width: 1280 });
    await agentsBoss.page.goto("http://agents.test/#/agents?session=master%2Fboss");
    await agentsBoss.page.getByText("Renamed from Previous coordinator").waitFor();
    for (const address of ["master/pipeline", "master/subagent"]) await agentsBoss.page.locator('.agents-detail-pane .agents-session-row[data-address="' + address + '"]').waitFor();
    assert.ok(await agentsBoss.page.getByRole("link", { name: "Open on master dashboard" }).isVisible(), "Agents remote boss keeps its dashboard link");
    assert.equal(await agentsBoss.page.getByText(/to see its swarm/i).count(), 0);
    assert.deepEqual(agentsBoss.errors, []); await agentsBoss.context.close();

    // status.host absent: infer the local host from the directory row whose session_id matches a local chat (peer/local).
    const inferred = await fixture(browser, { statusHostAbsent: true });
    await inferred.page.goto("http://agents.test/#/chat?s=local");
    await inferred.page.locator('.chat-session-link[data-address="peer/local"]').waitFor({ state: "attached" });
    for (const s of sessions.filter((s) => s.state !== "ended")) assert.equal(await inferred.page.locator('.chat-session-link[data-address="' + s.address + '"]').count(), chatVisible(s, "peer") ? 1 : 0, s.address + " (inferred host)");
    assert.equal(await inferred.page.locator('.chat-session-link').count(), 1, "only peer/local under inferred host");
    await chatLinksAreChats(inferred.page, "inferred chat");
    assert.deepEqual(inferred.errors, []); await inferred.context.close();

    const snapshots = [];
    for (const mode of ["error", "missing", "off"]) {
      const g = await fixture(browser, { busMode: mode });
      await g.page.goto("http://agents.test/#/chat?s=local");
      await g.page.locator(".chat-session-link").waitFor({ state: "attached" });
      await g.page.waitForResponse((r) => r.url().includes("/api/agents/status")).catch(() => {});
      snapshots.push(await g.page.locator(".chat-session-list").innerHTML());
      assert.equal(await g.page.locator(".chat-agent-filters").isVisible(), false);
      assert.equal(await g.page.locator(".chat-error").isVisible(), false);
      assert.deepEqual(g.errors, []); await g.context.close();
    }
    assert.equal(snapshots[0], snapshots[1]); assert.equal(snapshots[1], snapshots[2]);
    const desktop = await fixture(browser, { width: 1280 });
    await desktop.page.goto('http://agents.test/#/agents?session=master%2Fworker');
    await desktop.page.getByText('Renamed from Previous worker').waitFor();
    assert.ok(await desktop.page.locator('.agents-list-pane').isVisible());
    assert.ok(await desktop.page.locator('.agents-detail-pane').isVisible());
    await desktop.page.locator('.agents-back').focus(); await desktop.page.keyboard.press('Enter');
    await desktop.page.locator('.agents-host').first().waitFor();
    assert.deepEqual(desktop.errors, []); await desktop.context.close();
  } finally { await browser.close(); }
});
test("peer-class letters render as quiet timeline rows while progress keeps its Nx revision", { skip: !chromium && "Playwright unavailable", timeout: 120000 }, async () => {
  const browser = await chromium.launch({ headless: true, ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {}) });
  try {
    const peer = { id: "peer-1", thread: summary.thread, from: "master/worker", from_role: "worker", to: "peer/boss", kind: "turn_ended", kind_class: "peer",
      text: "Peer <b>sync</b> done", created_at: now + 4, updated_at: now + 5, revision: 3 };
    const f = await fixture(browser, { extraMessages: [peer] }), p = f.page;
    await p.goto("http://agents.test/#/agents?mode=threads&thread=" + encodeURIComponent(summary.thread));
    await p.locator(".agents-peer-letter").waitFor();
    assert.equal(await p.locator('.agents-letter[data-letter="peer-1"]').count(), 0, "peer is not a mail card");
    const row = p.locator(".agents-peer-letter");
    const text = await row.innerText();
    assert.ok(text.includes("Peer · turn ended") && text.includes("Peer <b>sync</b> done") && text.includes("updated 3x, last"), text);
    assert.equal(await row.locator("b").count(), 0);
    assert.equal(await row.locator("details, .agents-receipt").count(), 0);
    // normal mail cards are unchanged and progress still shows its 14x revision
    assert.deepEqual(await p.locator(".agents-letter").evaluateAll((els) => els.map((el) => el.dataset.kind)), ["request", "started", "progress", "done", "done"]);
    assert.ok((await p.locator('.agents-letter[data-kind="progress"]').innerText()).includes("updated 14x, last"));
    await fits(p, "peer thread");
    assert.deepEqual(f.errors, []); await f.context.close();
  } finally { await browser.close(); }
});
test("redirected receipts show the original ended address instead of a queued label", { skip: !chromium && "Playwright unavailable", timeout: 120000 }, async () => {
  const browser = await chromium.launch({ headless: true, ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {}) });
  try {
    const redirected = { id: "redirected", thread: summary.thread, from: "master/worker", to: "peer/dashboard-human", kind: "done",
      text: "Result redirected to the human", created_at: now + 7, refs: { redirected_from: "peer/abc" },
      receipts: [{ recipient: "peer/dashboard-human", state: "queued", offline_since: now - 400, reason: "redirected from peer/abc" }] };
    const f = await fixture(browser, { extraMessages: [redirected] }), p = f.page;
    await p.goto("http://agents.test/#/agents?mode=threads&thread=" + encodeURIComponent(summary.thread));
    const receipt = p.locator('.agents-letter[data-letter="redirected"] .agents-receipt');
    await receipt.waitFor();
    assert.equal(await receipt.locator(".v2-status span:not(.glyph)").textContent(), "redirected from peer/abc");
    assert.ok((await receipt.innerText()).includes("Reason: redirected from peer/abc"));
    assert.deepEqual(f.errors, []); await f.context.close();
  } finally { await browser.close(); }
});
test("recipient_gone thread shows the warn chip, ended detail and a confirmed Reopen with new boss action", { skip: !chromium && "Playwright unavailable", timeout: 120000 }, async () => {
  const browser = await chromium.launch({ headless: true, ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {}) });
  try {
    for (const width of [390, 1280]) {
      const gone = { recipient_gone: true, gone_session: "master/worker", gone_since: now - 90 };
      const f = await fixture(browser, { threadStatus: "recipient_gone", gone, width, mobile: width < 600 }), p = f.page;
      await p.goto("http://agents.test/#/agents?mode=threads");
      const rowChip = p.locator('.agents-thread-row .v2-status[data-state="warn"]').filter({ hasText: "recipient gone" });
      await rowChip.waitFor();
      await p.locator(".agents-thread-row").click();
      const header = p.locator(".agents-thread-detail > .agents-meta .v2-status").first();
      await header.waitFor();
      assert.equal(await header.getAttribute("data-state"), "warn", "recipient_gone is a warn chip");
      assert.equal(await header.locator("span:not(.glyph)").textContent(), "recipient gone");
      const ended = p.locator('.agents-thread-detail .agents-gone[data-gone="master/worker"]');
      const endedText = await ended.innerText();
      assert.ok(endedText.startsWith("recipient master/worker ended "), endedText);
      assert.equal(await ended.locator(".agents-time").getAttribute("title"), await p.evaluate((ts) => V2.fmt.abs(ts), gone.gone_since));
      // Only Reopen (primary) + Close; Continue is for needs_human/waiting_for_human.
      assert.deepEqual(await p.locator(".agents-thread-detail .agents-actions button[data-action]").evaluateAll((els) =>
        els.filter((el) => ["continue", "reopen", "close"].includes(el.dataset.action)).map((el) => [el.dataset.action, el.textContent, el.classList.contains("primary")])),
      [["reopen", "Reopen with new boss", true], ["close", "Close thread", false]]);
      await fits(p, "recipient gone " + width);
      if (width === 390) await screenshot(p, "thread-recipient-gone");
      // Cancelling the confirmation sends nothing.
      await p.getByRole("button", { name: "Reopen with new boss", exact: true }).click();
      const dialog = p.getByRole("dialog");
      assert.equal(await dialog.locator(".v2-dialog-title").textContent(), "Reopen this thread?");
      assert.equal(await dialog.locator(".v2-dialog-body").textContent(),
        "Sends the thread digest as a new request to master; a fresh boss session will be opened there (one more spawn).");
      await dialog.getByRole("button", { name: "Keep thread", exact: true }).click();
      assert.equal(f.posts.filter((post) => post.path.endsWith("/reopen")).length, 0, "cancel posts nothing");
      await p.getByRole("button", { name: "Reopen with new boss", exact: true }).click();
      await p.getByRole("dialog").getByRole("button", { name: "Reopen", exact: true }).click();
      await p.getByText("Reopen sent", { exact: true }).waitFor();
      assert.deepEqual(f.posts.filter((post) => post.path.endsWith("/reopen")), [{ path: "/api/agents/threads/reopen", body: { thread: summary.thread, by: "dashboard-human", confirmed_action: "reopen" } }]);
      // After the PO answers the thread is a fresh request again: no gone detail, no Reopen button.
      await p.waitForFunction(() => !document.querySelector(".agents-gone") && !document.querySelector('[data-action="reopen"]'));
      assert.deepEqual(f.errors, []); await f.context.close();
    }
  } finally { await browser.close(); }
});

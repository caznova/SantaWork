"use strict";
// Headless Chrome layout regression: exercise the real swarm tab with a deterministic API fixture.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { setTimeout: delay } = require("node:timers/promises");

const root = path.resolve(__dirname, "..", "dashboard", "v2", "static");
const chrome = process.env.CHROME_BIN || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const event = (id, tool, input) => ({ id, ts: 1792240000 + id, event_type: "PreToolUse", tool_name: tool, tool_input: input });
const child = (kind, id, events) => ({ kind, id, node_id: `session-boss|${id}`, agent_id: id,
  label: `${kind} ${id}`, status: "running", running: true, worktree: `/tmp/${id}`,
  worktree_exists: true, events, live_log: ["stdout line"] });
const boss = { id: "session-boss|boss", session_id: "session-boss", agent_id: "boss", label: "Boss",
  status: "active", running: true, events: [event(1, "Read", "/tmp/boss-file")], children: [
    child("subagent", "sub-a", [event(2, "Read", "/tmp/sub-file")]),
    child("swarm", "worker-a", [event(3, "Bash", "node --check script.js")]),
    child("script", "script-a", [event(4, "Bash", "test script output")]),
  ] };
const api = {
  "/api/hierarchy": { projects: [{ name: "Layout test", bosses: [boss], orphans: [] }] },
  "/api/profiler": { agents: [] }, "/api/status": { pools: [] },
  "/api/timeline": { agents: [], spans: [] }, "/api/project_status": {},
  "/api/events": { events: [boss.events[0], ...boss.children.flatMap((item) => item.events)].map((ev) => ({
    ...ev, tool_output: "", tool_input_len: ev.tool_input.length, tool_output_len: 0, truncated: false,
  })) },
  "/v2api/agent_log": { available: true, entries: [
    { ts: Date.now() / 1000 - 2, kind: "thinking", text: "Reason about layout" },
    { ts: Date.now() / 1000 - 1, kind: "text", text: "The reply is visible" },
  ] },
};
const mime = { ".html": "text/html", ".css": "text/css", ".js": "text/javascript" };
const server = http.createServer((req, res) => {
  const pathname = new URL(req.url, "http://localhost").pathname;
  if (pathname.startsWith("/api/") || pathname.startsWith("/v2api/")) {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(api[pathname] || {}));
    return;
  }
  const file = path.resolve(root, "." + (pathname === "/" ? "/index.html" : pathname));
  if (!file.startsWith(root + path.sep)) { res.writeHead(404); res.end(); return; }
  fs.readFile(file, (error, body) => {
    if (error) { res.writeHead(404); res.end(); return; }
    res.writeHead(200, { "Content-Type": mime[path.extname(file)] || "text/plain" });
    res.end(body);
  });
});

async function connect(wsUrl) {
  const ws = new WebSocket(wsUrl);
  await new Promise((resolve, reject) => {
    ws.addEventListener("open", resolve, { once: true });
    ws.addEventListener("error", reject, { once: true });
  });
  let nextId = 0;
  const pending = new Map();
  const events = [];
  ws.addEventListener("message", (e) => {
    const msg = JSON.parse(e.data);
    if (msg.id) {
      const task = pending.get(msg.id);
      if (!task) return;
      pending.delete(msg.id);
      msg.error ? task.reject(new Error(JSON.stringify(msg.error))) : task.resolve(msg.result);
    } else events.push(msg);
  });
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++nextId;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params }));
  });
  return { send, events, close: () => ws.close() };
}

async function main() {
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  const profile = fs.mkdtempSync(path.join(require("node:os").tmpdir(), "swarm-layout-"));
  const chromeProc = spawn(chrome, ["--headless=new", "--no-first-run", "--no-default-browser-check",
    "--disable-gpu", "--remote-debugging-port=0", `--user-data-dir=${profile}`, "about:blank"],
    { stdio: ["ignore", "ignore", "pipe"] });
  let stderr = "";
  chromeProc.stderr.on("data", (chunk) => { stderr += chunk; });
  let browser;
  try {
    const portFile = path.join(profile, "DevToolsActivePort");
    for (let n = 0; n < 100 && !fs.existsSync(portFile); n++) {
      if (chromeProc.exitCode !== null) throw new Error(`Chrome exited: ${stderr}`);
      await delay(100);
    }
    assert.ok(fs.existsSync(portFile), `Chrome did not expose CDP: ${stderr}`);
    const [port] = fs.readFileSync(portFile, "utf8").split("\n");
    const pages = await (await fetch(`http://127.0.0.1:${port}/json`)).json();
    browser = await connect(pages.find((page) => page.type === "page").webSocketDebuggerUrl);
    await browser.send("Page.enable");
    await browser.send("Runtime.enable");
    const results = [];
    for (const viewport of [375, 1024, 1600, 2560]) {
      await browser.send("Emulation.setDeviceMetricsOverride", { width: viewport, height: 900, deviceScaleFactor: 1, mobile: false });
      await browser.send("Page.navigate", { url: `${base}/#/swarm` });
      let status;
      for (let attempt = 0; attempt < 100; attempt++) {
        status = await browser.send("Runtime.evaluate", { expression: `(() => {
          const cards = [...document.querySelectorAll('.sw-ev-card')];
          return { ready: cards.length === 4, errors: document.querySelector('.v2-error')?.textContent || '' };
        })()`, returnByValue: true });
        if (status.result.value.ready || status.result.value.errors) break;
        await delay(100);
      }
      assert.ok(status.result.value.ready, `No swarm cards at ${viewport}: ${JSON.stringify(status.result.value)}`);
      const cardsReady = await browser.send("Runtime.evaluate", { expression: `(() => {
        const cards = [...document.querySelectorAll('.sw-ev-card')];
        return cards.length === 4 && cards.every((card) => card.querySelector('.sw-ev-line:not(.sw-agent-log-line)'));
      })()`, returnByValue: true });
      assert.ok(cardsReady.result.value, `Tool input fixture missing at ${viewport}`);
      let drawerOpened = false;
      for (let attempt = 0; attempt < 100; attempt++) {
        const opened = await browser.send("Runtime.evaluate", { expression: `(() => {
          const button = document.querySelector('.sw-ev-card.is-child .sw-card-head button[data-focus-key^="card-full:"]');
          if (!button) return false;
          button.click();
          return !!document.querySelector('.sw-full-list');
        })()`, returnByValue: true });
        if (opened.result.value) { drawerOpened = true; break; }
        await delay(100);
      }
      assert.ok(drawerOpened, `Full-log drawer did not open at ${viewport}`);
      let logsReady = false;
      for (let attempt = 0; attempt < 100; attempt++) {
        const logs = await browser.send("Runtime.evaluate", { expression: `(() => {
          const text = document.querySelector('.sw-full-list')?.textContent || '';
          return text.includes('Reason about layout') && text.includes('The reply is visible');
        })()`, returnByValue: true });
        if (logs.result.value) { logsReady = true; break; }
        await delay(100);
      }
      assert.ok(logsReady, `Thinking/reply did not load in full-log drawer at ${viewport}`);
      const data = await browser.send("Runtime.evaluate", { expression: `(() => {
        const width = (node) => node.getBoundingClientRect().width;
        const stream = (card) => card.querySelector('.sw-ev-stream');
        const row = (card) => card.querySelector('.sw-ev-line:not(.sw-agent-log-line)');
        const input = (card) => row(card).querySelector('.sw-ev-input');
        const card = (kind) => [...document.querySelectorAll('.sw-ev-card.is-child')].find((node) => node.querySelector('.sw-role-tag').textContent === kind);
        const metrics = (node) => ({ card: width(node), stream: width(stream(node)),
          row: width(row(node)), input: width(input(node)), grid: getComputedStyle(row(node)).gridTemplateColumns,
          inputTop: input(node).getBoundingClientRect().top, toolTop: row(node).querySelector('.sw-ev-tool').getBoundingClientRect().top });
        const children = [...document.querySelectorAll('.sw-ev-card.is-child')];
        const grid = document.querySelector('.sw-child-grid');
        const drawer = document.querySelector('.sw-wide-drawer');
        const full = document.querySelector('.sw-full-list');
        const drawerFilter = document.querySelector('.sw-full-filter');
        drawerFilter.value = 'no-match-in-this-fixture';
        drawerFilter.dispatchEvent(new Event('input', { bubbles: true }));
        const filtered = full.textContent.includes('No lines match this filter');
        drawerFilter.value = '';
        drawerFilter.dispatchEvent(new Event('input', { bubbles: true }));
        const toggle = [...drawer.querySelectorAll('button')].find((node) => node.textContent === 'Thinking: on');
        toggle?.click();
        const hiddenThinking = !full.textContent.includes('Reason about layout');
        toggle?.click();
        const restoredThinking = full.textContent.includes('Reason about layout');
        return { viewport: innerWidth, documentWidth: document.documentElement.scrollWidth,
          gridWidth: width(grid), gridColumns: getComputedStyle(grid).gridTemplateColumns,
          childrenTop: children.map((node) => node.getBoundingClientRect().top),
          boss: metrics(document.querySelector('.sw-ev-card.is-boss')),
          subagent: metrics(card('subagent')), worker: metrics(card('swarm worker')),
          script: metrics(card('script')),
          drawerWidth: width(drawer), fullWidth: width(full), fullContentWidth: width(full.querySelector('.sw-full-row')),
          fullInput: width(full.querySelector('.sw-log-text')),
          thinking: full.textContent.includes('Reason about layout'), reply: full.textContent.includes('The reply is visible'),
          filtered, hiddenThinking, restoredThinking };
      })()`, returnByValue: true });
      assert.ifError(data.exceptionDetails && new Error(JSON.stringify(data.exceptionDetails)));
      const item = data.result.value;
      results.push(item);
      assert.ok(item.documentWidth <= viewport, `Horizontal page overflow at ${viewport}: ${JSON.stringify(item)}`);
      assert.ok(item.thinking && item.reply && item.filtered && item.hiddenThinking && item.restoredThinking,
        `Full-log lines/filter/toggle failed at ${viewport}: ${JSON.stringify(item)}`);
      for (const name of ["boss", "subagent", "worker", "script"]) {
        const m = item[name];
        assert.ok(m.input > 0, `${name} input collapsed at ${viewport}: ${JSON.stringify(m)}`);
        assert.ok(m.stream >= m.card - 30, `${name} console did not fill card at ${viewport}: ${JSON.stringify(m)}`);
        assert.ok(m.row >= m.stream - 12, `${name} row did not fill console at ${viewport}: ${JSON.stringify(m)}`);
        if (viewport === 375) assert.ok(m.inputTop > m.toolTop, `${name} input did not wrap at 375px`);
      }
      assert.ok(item.fullContentWidth > 0 && item.fullWidth > 0 && item.fullInput > 0 && item.drawerWidth <= viewport,
        `Full log drawer missing at ${viewport}: ${JSON.stringify(item)}`);
      if (viewport === 1600) {
        assert.ok(item.subagent.card >= item.gridWidth - 2, `Subagent not full-width at 1600: ${JSON.stringify(item)}`);
        assert.equal(new Set(item.childrenTop).size, 3, "Child cards did not stack in rows at 1600");
      }
      if (viewport === 2560) {
        assert.ok(item.subagent.card >= 720, `Child card under 720px at 2560: ${JSON.stringify(item)}`);
        assert.equal(new Set(item.childrenTop).size, 2, "Two columns did not activate at 2560");
      }
    }
    process.stdout.write(JSON.stringify(results, null, 2) + "\n");
  } finally {
    browser?.close();
    chromeProc.kill();
    await new Promise((resolve) => chromeProc.once("close", resolve));
    await new Promise((resolve) => server.close(resolve));
    fs.rmSync(profile, { recursive: true, force: true });
  }
}
main().catch((error) => { console.error(error); process.exitCode = 1; });

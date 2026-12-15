"use strict";
// Chromium 390x844 against a REAL dashboard (server.py handler, temp HOME, configured bus): no route mocks, the
// page loads its real assets and calls the real /api/agents/* routes. The server is started by the caller
// (tests/test_agent_bus_corefix_directory.py). Usage: node agent_bus_server_render.cjs <base url> <thread> <outdir>
const assert = require("node:assert/strict");
const path = require("node:path");
let chromium;
try { ({ chromium } = require("playwright")); }
catch { ({ chromium } = require("/tmp/santa-pw/node_modules/playwright")); }
const [base, thread, outDir] = process.argv.slice(2);
(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, reducedMotion: "reduce" });
    const failures = [];
    page.on("pageerror", (e) => failures.push("pageerror " + e.message));
    page.on("response", (r) => { if (r.url().startsWith(base) && r.status() >= 500) failures.push(r.status() + " " + r.url()); });
    const views = [
      ["directory", "#/agents", '.agents-host[data-host="peer"] .agents-session-row'],
      ["thread", "#/agents?mode=threads&thread=" + encodeURIComponent(thread), ".agents-timeline .agents-letter"],
      ["chat-list", "#/chat", ".chat-agent-filters:not([hidden])"],
    ];
    for (const [name, hash, selector] of views) {
      await page.goto(base + "/" + hash);
      if (name === "chat-list") await page.locator(".chat-list-toggle").click();
      await page.locator(selector).first().waitFor({ timeout: 15000 });
      await page.waitForTimeout(800);
      const width = await page.evaluate(() => document.documentElement.scrollWidth);
      assert(width <= 390, `${name}: scrollWidth ${width} > 390`);
      if (name === "directory") {
        const subs = await page.locator('.agents-session-row .agents-badge:text-is("subagent")').count();
        assert.equal(subs, 3, "subagent badges in the directory");
        console.log("subagent rows=" + subs);
      }
      if (name === "chat-list") {
        const response = await page.request.get(base + "/api/agents/sessions");
        assert.equal(response.status(), 200);
        const { sessions } = await response.json();
        const chats = await page.request.get(base + "/api/svc/chat/sessions");
        assert.equal(chats.status(), 200);
        assert.deepEqual((await chats.json()).sessions, [], "hook-only fixture has no local chats");
        assert.equal(await page.locator(".chat-session-link").count(), 0, "directory-only sessions hidden in Chat");
        await page.screenshot({ path: path.join(outDir, "chat-list.png") });
        const boss = sessions.find((s) => s.role === "boss");
        await page.goto(base + "/#/agents?session=" + encodeURIComponent(boss.address));
        await page.locator(".agents-detail-pane .agents-session-row").first().waitFor();
        assert.equal(await page.locator(".agents-detail-pane .agents-session-row").count(), 3, "Agents boss retains subagents");
        await page.locator(".agents-detail-pane .agents-session-row").first().click();
        await page.locator('.agents-detail-pane .agents-badge:text-is("subagent")').waitFor();
        assert(await page.evaluate(() => document.documentElement.scrollWidth <= 390));
        console.log("R8 real HTTP: hook-only Chat empty; Agents boss child navigation works");
        continue;
      }
      const file = path.join(outDir, name + ".png");
      await page.screenshot({ path: file });
      console.log(`${name} scrollWidth=${width} PNG=${file}`);
    }
    assert.deepEqual(failures, [], failures.join('\n'));
  } finally { await browser.close(); }
})().catch((e) => { console.error(e); process.exitCode = 1; });

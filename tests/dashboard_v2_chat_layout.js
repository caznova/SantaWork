"use strict";
// Requires Playwright 1.60.0 via a temporary NODE_PATH, not a repo dependency.
// Install: npm --prefix /tmp/santa-pw install playwright@1.60.0; npx --prefix /tmp/santa-pw playwright install chromium webkit
// Run from repo root: NODE_PATH=/tmp/santa-pw/node_modules node tests/dashboard_v2_chat_layout.js
// Real v2 UI, fixture APIs only: never sends messages to a running dashboard.
// Optional CHAT_ROOT=<static dir> serves another build (e.g. the pre-fix baseline) to prove the checks fail on old code.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium, webkit } = require("playwright");
const root = path.resolve(process.env.CHAT_ROOT || path.join(__dirname, "../dashboard/v2/static"));
const chat = { session_id: "fixture", title: "Long conversation ".repeat(20), no_project: true,
  model: "provider/" + "long-model-name-".repeat(20), effort: "high", cwd: "" };

async function legacyLayout() {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch({ headless: true });
    try {
      for (const [width, height] of [[350, 760], [402, 874], [874, 402], [1280, 800], [402, 450], [874, 280]]) {
        for (const open of [false, true]) {
          const page = await browser.newPage({ viewport: { width, height }, reducedMotion: "reduce" });
          await page.route("**/*", (route) => {
            const pathname = new URL(route.request().url()).pathname;
            if (pathname.startsWith("/api/")) {
              const data = pathname.endsWith("/sessions") ? { sessions: open ? [chat] : [] } :
                pathname.endsWith("/history") ? { ...chat, messages: [], end: 0 } :
                pathname.endsWith("/tail") ? { session_id: chat.session_id, busy: false, messages: [] } :
                pathname.endsWith("/overview") ? { projects: [], permission_modes: ["bypassPermissions"] } :
                pathname.endsWith("/models") ? { models: [{ id: chat.model }] } : {};
              return route.fulfill({ json: data });
            }
            const file = pathname === "/tabs/chat.css" && process.env.CHAT_CSS ? process.env.CHAT_CSS :
              path.join(root, pathname === "/" ? "index.html" : pathname);
            const contentType = file.endsWith(".js") ? "application/javascript" : file.endsWith(".css") ? "text/css" : "text/html";
            return route.fulfill({ body: fs.readFileSync(file), contentType });
          });
          await page.goto("http://chat.test/#/chat?" + (open ? "s=fixture" : "new=1"));
          // The real #bottom-nav ships in index.html; only add one when serving an older CHAT_ROOT build.
          await page.evaluate(() => {
            document.documentElement.classList.add("is-ios-app");
            if (!document.getElementById("bottom-nav")) {
              const nav = document.createElement("nav");
              nav.id = "bottom-nav";
              nav.className = "bottom-nav";
              document.body.append(nav);
            }
          });
          const effort = page.locator("#composer-effort");
          await effort.waitFor();
          if (open) await page.waitForFunction(() => document.querySelector("#composer-effort").value === "high");
          await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
          const metrics = await page.evaluate(() => {
            const control = document.querySelector("#composer-effort"), r = control.getBoundingClientRect();
            const composer = document.querySelector(".chat-composer").getBoundingClientRect();
            const style = getComputedStyle(control);
            return { x: r.x, y: r.y, width: r.width, height: r.height, bottom: r.bottom,
              composerBottom: composer.bottom, navHeight: document.querySelector("#bottom-nav").offsetHeight, overflow: document.documentElement.scrollWidth > innerWidth,
              hit: document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === control,
              color: style.color, background: style.backgroundColor };
          });
          const label = `${engine.name()} ${width}x${height} ${open ? "resumed/long-model" : "new/no-project"}`;
          assert.ok(metrics.height >= 44 && metrics.width >= 44, label + " touch target");
          assert.ok(metrics.y >= 0 && metrics.bottom <= height && metrics.composerBottom <= height, label + " clipped composer: " + JSON.stringify(metrics));
          assert.ok(metrics.hit && !metrics.overflow, label + " inaccessible/overflow");
          // --bottom-nav-h: 0 on desktop (>= 900px) and short screens (<= 500px tall), 56px on phones/tablets.
          assert.equal(metrics.navHeight, width >= 900 || height <= 500 ? 0 : 56, label + " bottom nav height");
          assert.ok(Math.abs(metrics.composerBottom - (height - metrics.navHeight)) <= 1, label + " composer must end at the bottom nav");
          await effort.focus();
          assert.equal(await effort.evaluate((el) => document.activeElement === el), true);
          // WebKit on macOS skips buttons unless full keyboard access (Alt+Tab) is used.
          await page.keyboard.press(engine === webkit ? "Alt+Tab" : "Tab");
          assert.equal(await page.evaluate(() => document.activeElement.textContent), "Attach");
          if (!open) { await effort.selectOption("max"); assert.equal(await effort.inputValue(), "max"); }
          if (open) {
            if (await page.getByRole("button", { name: "Settings", exact: true }).isVisible())
              await page.getByRole("button", { name: "Settings", exact: true }).click();
            else { await page.getByRole("button", { name: "More chat actions" }).click(); await page.getByRole("menuitem", { name: "Settings" }).click(); }
            const settings = page.locator(".v2-drawer .chat-effort");
            assert.equal(await settings.inputValue(), "high");
            assert.ok((await settings.boundingBox()).height >= 44);
            await page.keyboard.press("Escape");
            const modelButton = page.locator(".chat-model-settings-button");
            if (await modelButton.isVisible()) await modelButton.click();
            else { await page.getByRole("button", { name: "More chat actions" }).click(); await page.getByRole("menuitem", { name: "Model", exact: true }).click(); }
            await page.getByRole("dialog", { name: "Model", exact: true }).getByLabel("Filter models").waitFor();
          }
          await page.keyboard.press("Escape");
          await page.emulateMedia({ colorScheme: "dark" });
          const contrast = await effort.evaluate((el) => {
            const luminance = (color) => color.match(/\d+/g).slice(0, 3).map(Number).map(v => {
              v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
            }).reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
            const s = getComputedStyle(el), a = luminance(s.color), b = luminance(s.backgroundColor);
            return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
          });
          assert.ok(contrast >= 4.5, label + " dark text contrast");
          await page.goto("http://chat.test/#/chat?full=1&new=1");
          await page.waitForFunction(() => document.documentElement.classList.contains("chat-fullscreen"));
          const full = await effort.boundingBox();
          assert.ok(full.y >= 0 && full.y + full.height <= height, label + " full screen effort");
          assert.equal(await page.locator("#bottom-nav").evaluate(nav => nav.offsetHeight), 0, label + " fullscreen bottom nav");
          console.log(label + " " + JSON.stringify(metrics));
          await page.close();
        }
      }
    } finally { await browser.close(); }
  }
}

// ---------------------------------------------------------------------------------------------
// Mobile polish regression checks. Same real v2 UI + fixture APIs as above. Every check is
// recorded (not thrown) so one run lists every unmet requirement instead of stopping at the first.
// Touch contexts (isMobile + hasTouch) so `(pointer: coarse)` matches. Assertions are on geometry,
// ARIA/focus behaviour and DOM safety; the only class names used are the public hooks
// .chat-table-wrap, .chat-model-button, .chat-code, .chat-scroller, .chat-latest, .chat-composer.
// ---------------------------------------------------------------------------------------------
const failures = [];
function check(condition, label, detail) {
  if (!condition) failures.push(label + (detail === undefined ? "" : " :: " + JSON.stringify(detail)));
}
const mobileChat = { session_id: "fixture", title: "Mobile polish fixture", no_project: true,
  model: "provider/claude-test-model", effort: "high", cwd: "" };
const LONG_URL = "https://example.com/" + "very-long-path-segment/".repeat(14) + "end?query=" + "x".repeat(80);
const WIDE_LINE = "const wide = " + JSON.stringify("w".repeat(260)) + "; // " + "no-wrap ".repeat(20);
const tableCols = Array.from({ length: 8 }, (_, i) => "Column" + (i + 1));
const markdown = [
  "# Heading one that is deliberately long so it must wrap inside a narrow phone viewport instead of overflowing",
  "## Heading two with `inline code` and **bold**",
  "- bullet one with a fairly long sentence that keeps going and going so it wraps on narrow screens",
  "- bullet two " + "unbroken".repeat(12),
  "1. numbered one",
  "2. numbered two",
  "",
  "| " + tableCols.join(" | ") + " |",
  "| " + tableCols.map(() => "---").join(" | ") + " |",
  "| " + tableCols.map((c, i) => "cell-" + i + "-" + "unbreakable".repeat(3)).join(" | ") + " |",
  "| " + tableCols.map((c, i) => "second-row-" + i + "-" + "value".repeat(4)).join(" | ") + " |",
  "",
  "```bash", WIDE_LINE, WIDE_LINE, "```",
  "",
  "Link: " + LONG_URL,
].join("\n");
const hostile = [
  "Hostile <img src=x onerror=\"window.__xss=1\"> and <script>window.__xss=2</script> literal.",
  "[bad](javascript:window.__xss=3) and [good](https://example.com/safe).",
  "Reference (https://example.com/punctuation).",
].join("\n");
const mobileMessages = [
  { uuid: "m1", sender: "user", ts: 1760000000, blocks: [{ type: "text", text: "Show everything " + LONG_URL }] },
  { uuid: "m2", sender: "assistant", ts: 1760000001, blocks: [
    { type: "thinking", text: "Thinking about " + "a-very-long-unbroken-token-".repeat(12) + "\n" + WIDE_LINE },
    { type: "text", text: markdown },
    { type: "tool_use", id: "t1", name: "Bash", input: { command: "ls -la /" + "very/long/path/".repeat(20) + " && echo " + "z".repeat(120) } },
    { type: "tool_result", tool_use_id: "t1", text: Array.from({ length: 30 }, () => WIDE_LINE).join("\n") },
  ] },
  { uuid: "m3", sender: "assistant", ts: 1760000002, blocks: [{ type: "text", text: hostile }] },
  ...Array.from({ length: 6 }, (_, i) => ({ uuid: "f" + i, sender: "assistant", ts: 1760000003 + i,
    blocks: [{ type: "text", text: "Filler paragraph " + i + " " + "lorem ipsum ".repeat(30) }] })),
];
const portraits = [[390, 844, "portrait"], [440, 956, "portrait"], [440, 600, "portrait-reduced"]];
const landscapes = [[956, 440, "landscape"], [956, 260, "landscape-short"]];
const settle = (page) => page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));

async function installFixture(page, tailQueue) {
  await page.route("**/*", (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname.startsWith("/api/")) {
      const data = pathname.endsWith("/sessions") ? { sessions: [mobileChat] } :
        pathname.endsWith("/history") ? { ...mobileChat, messages: mobileMessages, start: 0, end: 1, has_more: false } :
        pathname.endsWith("/tail") ? (tailQueue.shift() || { session_id: mobileChat.session_id, busy: false, messages: [] }) :
        pathname.endsWith("/overview") ? { projects: [], permission_modes: ["bypassPermissions"] } :
        pathname.endsWith("/models") ? { models: [{ id: mobileChat.model }] } : {};
      return route.fulfill({ json: data });
    }
    const file = path.join(root, pathname === "/" ? "index.html" : pathname);
    if (!file.startsWith(root) || !fs.existsSync(file)) return route.fulfill({ status: 404, body: "" });
    const contentType = file.endsWith(".js") ? "application/javascript" : file.endsWith(".css") ? "text/css" : "text/html";
    return route.fulfill({ body: fs.readFileSync(file), contentType });
  });
}
async function openChat(browser, width, height, scheme, init) {
  const context = await browser.newContext({ viewport: { width, height }, reducedMotion: "reduce", colorScheme: scheme,
    isMobile: true, hasTouch: true, deviceScaleFactor: 2 });
  const page = await context.newPage();
  page.setDefaultTimeout(5000); // a hidden/covered control should fail fast, not stall for 30s
  const tailQueue = [];
  if (init) await page.addInitScript(init);
  await installFixture(page, tailQueue);
  await page.goto("http://chat.test/#/chat?s=fixture");
  await page.locator(".chat-message").first().waitFor();
  await page.waitForFunction(() => document.querySelector("#composer-effort")?.value === "high");
  await page.evaluate(() => document.querySelectorAll(".chat-scroller details").forEach((d) => { d.open = true; }));
  await settle(page);
  return { context, page, tailQueue };
}

// Content: tables/code scroll inside their own box, nothing widens the document.
async function checkContent(page, label, width) {
  const m = await page.evaluate((width) => {
    const rect = (e) => { const r = e.getBoundingClientRect(); return { left: r.left, right: r.right }; };
    const scrollInside = (e) => { const before = e.scrollLeft; e.scrollLeft = 40; const moved = e.scrollLeft > before; e.scrollLeft = before; return moved; };
    const wraps = [...document.querySelectorAll(".chat-table-wrap")].map((w) => ({ hasTable: Boolean(w.querySelector("table")),
      scrollWidth: w.scrollWidth, clientWidth: w.clientWidth, overflowX: getComputedStyle(w).overflowX, ...rect(w), scrolls: scrollInside(w) }));
    const codes = [...document.querySelectorAll(".chat-code")].map((c) => ({ scrollWidth: c.scrollWidth, clientWidth: c.clientWidth,
      overflowX: getComputedStyle(c).overflowX, ...rect(c), scrolls: scrollInside(c) }));
    const url = [...document.querySelectorAll(".chat-markdown p")].find((p) => p.textContent.includes("example.com/very-long"));
    const outer = [".chat-message", ".chat-detail", ".chat-code-wrap", ".chat-markdown", "h1", "h2", "ul", "ol"].flatMap((s) =>
      [...document.querySelectorAll(".chat-scroller " + s)].map((e) => ({ s, ...rect(e) }))).filter((r) => r.left < -0.5 || r.right > width + 0.5);
    const scroller = document.querySelector(".chat-scroller");
    return { docWidth: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth), wraps, codes,
      url: url ? { scrollWidth: url.scrollWidth, clientWidth: url.clientWidth, right: url.getBoundingClientRect().right } : null,
      outer, scrollerHeight: scroller.clientHeight };
  }, width);
  check(m.docWidth <= width + 1, label + " document must not overflow horizontally", { docWidth: m.docWidth, width });
  check(m.wraps.length >= 1 && m.wraps.every((w) => w.hasTable), label + " markdown table must render inside .chat-table-wrap", { wraps: m.wraps.length });
  for (const w of m.wraps) {
    check(w.scrollWidth > w.clientWidth && /auto|scroll/.test(w.overflowX) && w.scrolls, label + " .chat-table-wrap must scroll internally", w);
    check(w.left >= -0.5 && w.right <= width + 0.5, label + " .chat-table-wrap must stay inside viewport", w);
  }
  check(m.codes.length >= 1, label + " code block rendered");
  for (const c of m.codes) {
    check(c.scrollWidth > c.clientWidth && /auto|scroll/.test(c.overflowX) && c.scrolls, label + " .chat-code must scroll internally", c);
    check(c.left >= -0.5 && c.right <= width + 0.5, label + " .chat-code must stay inside viewport", c);
  }
  check(m.url && m.url.scrollWidth <= m.url.clientWidth + 1 && m.url.right <= width + 0.5, label + " long URL must wrap", m.url);
  check(m.outer.length === 0, label + " message/tool/thinking/heading/list boxes must stay inside viewport", m.outer.slice(0, 4));
  check(m.scrollerHeight > 0, label + " chat scroller needs positive height", m.scrollerHeight);
}

// Markdown from the transcript is untrusted: literal HTML stays text, javascript: never becomes a link.
async function checkMarkdownSafety(page, label) {
  const m = await page.evaluate(() => {
    const md = [...document.querySelectorAll(".chat-markdown")].find((e) => e.textContent.includes("Hostile"));
    const anchors = [...document.querySelectorAll(".chat-scroller a")].map((a) => ({ href: a.getAttribute("href"), rel: a.rel, target: a.target }));
    return { found: Boolean(md), text: md ? md.textContent : "", injected: md ? md.querySelectorAll("img, script, iframe, svg, [onerror]").length : -1,
      xss: window.__xss, anchors };
  });
  check(m.found, label + " hostile markdown fixture rendered");
  check(m.text.includes("<img src=x onerror=") && m.injected === 0 && m.xss === undefined, label + " literal <img onerror>/<script> must stay inert text", { injected: m.injected, xss: m.xss });
  check(m.anchors.every((a) => /^https?:\/\//.test(a.href || "")), label + " no unsafe href (javascript:) may be rendered", m.anchors);
  check(m.anchors.some((a) => a.href === "https://example.com/safe" && /noopener/.test(a.rel) && a.target === "_blank"), label + " safe https link must render with rel=noopener", m.anchors);
  check(m.anchors.some((a) => a.href === "https://example.com/punctuation"), label + " autolinks exclude trailing punctuation", m.anchors);
}

// Composer: Send gating, textarea auto-height, focus visibility, scroller survives at 956x260.
async function checkComposer(page, label, width, height) {
  const ta = page.locator(".chat-composer textarea"), send = page.getByRole("button", { name: "Send", exact: true });
  const taHeight = () => ta.evaluate((e) => Math.round(e.getBoundingClientRect().height));
  const geometry = () => page.evaluate(() => {
    const c = document.querySelector(".chat-composer").getBoundingClientRect(), t = document.querySelector(".chat-composer textarea").getBoundingClientRect();
    return { composerTop: c.top, composerBottom: c.bottom, taTop: t.top, taBottom: t.bottom,
      scroller: document.querySelector(".chat-scroller").clientHeight, innerHeight };
  });
  await ta.fill("");
  await ta.focus();
  check(await send.isDisabled(), label + " Send must be disabled while the message is empty");
  await ta.fill("hello");
  check(await send.isEnabled(), label + " Send must enable once text is typed");
  const one = await taHeight();
  check(one === 44, label + " one-line input keeps textarea at 44px", one);
  await ta.fill("");
  check(await send.isDisabled(), label + " Send must disable again after clearing");
  await ta.fill(Array.from({ length: 12 }, (_, i) => "line " + i).join("\n"));
  await settle(page);
  const tall = await taHeight(), g = await geometry();
  // Compact (height <= 500) deliberately stays one line so the transcript keeps its height.
  if (height <= 500) check(tall === 44, label + " compact viewport keeps the input at one line (44px)", tall);
  else check(tall > 44 && tall <= 140, label + " multi-line input grows but caps at 140px", tall);
  check(g.composerTop >= 0 && g.composerBottom <= height + 0.5 && g.taBottom <= height + 0.5, label + " focused composer stays visible", g);
  check(g.scroller > 0, label + " scroller keeps positive height with a tall draft", g);
  await ta.fill("");
  await settle(page);
  const reset = await taHeight();
  check(reset === 44, label + " textarea resets to 44px after clearing", reset);
  check(await send.isDisabled(), label + " Send disabled after clearing tall draft");
}

// Choosing a file through the real hidden <input type=file> must produce a chip and make an
// otherwise empty message sendable; Remove must undo it. (The change handler clears input.value
// right after reading `.files`, so a live FileList being emptied would show up as "no chip".)
async function checkAttachment(page, label) {
  const send = page.getByRole("button", { name: "Send", exact: true });
  await page.locator(".chat-composer textarea").fill("");
  check(await send.isDisabled(), label + " precondition: Send disabled with no text and no files");
  await page.locator(".chat-composer input[type=file]").setInputFiles({ name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("hello attachment") });
  try { await page.locator(".chat-attachment").waitFor({ timeout: 3000 }); }
  catch { check(false, label + " picked file must render a .chat-attachment chip"); return; }
  check(await page.locator(".chat-attachment-name").first().textContent() === "notes.txt", label + " chip shows the file name");
  check(await send.isEnabled(), label + " Send must enable for an attachment-only message");
  await page.getByRole("button", { name: "Remove notes.txt" }).click();
  check(await page.locator(".chat-attachment").count() === 0, label + " Remove must delete the chip");
  check(await send.isDisabled(), label + " Send must disable again after removing the only attachment");
}

// Coarse-pointer landscape: every visible chat control is a >=44px target.
async function checkTouchTargets(page, label, width, height) {
  const m = await page.evaluate(({ width, height }) => {
    const scroller = document.querySelector(".chat-scroller"), small = new Map();
    const visit = () => {
      for (const e of document.querySelectorAll(".t-chat button, .t-chat select, .t-chat input:not([type=file]):not([type=hidden]), .t-chat textarea")) {
        const r = e.getBoundingClientRect(), s = getComputedStyle(e);
        if (!r.width || !r.height || s.visibility !== "visible") continue;
        let box = { left: 0, top: 0, right: width, bottom: height };
        if (scroller.contains(e)) { const c = scroller.getBoundingClientRect(); box = { left: c.left, top: Math.max(c.top, 0), right: c.right, bottom: Math.min(c.bottom, height) }; }
        if (r.right <= box.left || r.left >= box.right || r.bottom <= box.top || r.top >= box.bottom) continue;
        if (Math.round(r.height) < 44 || Math.round(r.width) < 44)
          small.set(e, (e.getAttribute("aria-label") || e.textContent || e.tagName).trim().slice(0, 24) + " " + Math.round(r.width) + "x" + Math.round(r.height));
      }
    };
    const max = scroller.scrollHeight - scroller.clientHeight;
    for (const top of [0, max / 2, max]) { scroller.scrollTop = top; visit(); }
    scroller.scrollTop = 0;
    return { coarse: matchMedia("(pointer: coarse)").matches, small: [...small.values()] };
  }, { width, height });
  check(m.coarse, label + " (test emulation) pointer must be coarse");
  check(m.small.length === 0, label + " visible chat buttons/controls must be >=44x44 on coarse pointer", m.small);
}

// Collapsed mobile sidebar must be unreachable (keyboard + AT); open sheet makes the thread inert;
// Escape / selecting the current chat / New chat all close it with sane focus.
async function checkSidebar(page, label, engineName) {
  const tabKey = engineName === "webkit" ? "Alt+Tab" : "Tab";
  const state = () => page.evaluate(() => {
    const sidebar = document.querySelector(".chat-sidebar"), thread = document.querySelector(".chat-thread");
    const focusables = [...sidebar.querySelectorAll("button, input, a[href], select, textarea, [tabindex]")];
    const hidden = (e) => { const s = getComputedStyle(e); return s.visibility === "hidden" || s.display === "none" || Boolean(e.closest("[inert], [hidden]")); };
    return { focusables: focusables.length, reachable: focusables.filter((e) => !hidden(e)).length,
      reachableNames: focusables.filter((e) => !hidden(e)).map((e) => e.tagName + "." + e.className + "@" + getComputedStyle(e.closest(".chat-sidebar")).visibility),
      open: sidebar.classList.contains("is-open"), threadInert: Boolean(thread.inert || thread.closest("[inert]")),
      expanded: document.querySelector(".chat-list-toggle").getAttribute("aria-expanded") };
  });
  const tabWalk = async (count) => {
    await page.evaluate(() => { document.activeElement?.blur(); window.scrollTo(0, 0); });
    const seen = { sidebar: 0, thread: 0 };
    for (let i = 0; i < count; i++) {
      await page.keyboard.press(tabKey);
      const where = await page.evaluate(() => ({ sidebar: Boolean(document.activeElement?.closest(".chat-sidebar")), thread: Boolean(document.activeElement?.closest(".chat-thread")) }));
      if (where.sidebar) seen.sidebar++;
      if (where.thread) seen.thread++;
    }
    return seen;
  };
  const toggle = page.locator(".chat-list-toggle");
  const open = async () => {
    await toggle.click();
    await settle(page);
    await waitSheet("visible");
  };
  // Opening/closing may animate (children inherit visibility through their own transitions), so wait,
  // bounded, until every sidebar control has reached the target state; a sheet that never closes still fails.
  const waitSheet = (want) => page.waitForFunction((want) => [...document.querySelectorAll(".chat-sidebar button, .chat-sidebar input, .chat-sidebar a[href]")]
    .every((e) => getComputedStyle(e).visibility === want), want, { timeout: 1500 }).catch(() => {});
  const settleClosed = async () => { await settle(page); await waitSheet("hidden"); };
  let s = await state();
  check(s.focusables > 0 && s.reachable === 0, label + " closed sidebar controls must not be focusable/visible to AT", s);
  const closedWalk = await tabWalk(60);
  check(closedWalk.sidebar === 0, label + " Tab must never enter the closed sidebar", closedWalk);
  await page.evaluate(() => document.activeElement?.blur());
  await open();
  s = await state();
  check(s.open && s.expanded === "true" && s.reachable > 0, label + " opened sidebar must be reachable", s);
  check(s.threadInert, label + " thread must be inert while the sidebar is open", s);
  if (label.includes("portrait 390x844")) {
    await page.locator('.chat-session-link[aria-current="page"]').focus();
    await page.waitForResponse((response) => response.url().endsWith("/api/svc/chat/sessions"), { timeout: 12000 });
    await settle(page);
    check(await page.evaluate(() => document.activeElement?.classList.contains("chat-session-link")), label + " session polling preserves sheet focus");
  }
  const openWalk = await tabWalk(25);
  check(openWalk.thread === 0 && openWalk.sidebar > 0, label + " Tab stays inside the open sidebar, never the conversation", openWalk);
  await page.locator(".chat-sidebar input[type=search]").focus();
  await page.keyboard.press("Escape");
  await settleClosed();
  s = await state();
  const restored = await page.evaluate(() => document.activeElement === document.querySelector(".chat-list-toggle"));
  check(!s.open && s.expanded === "false" && restored, label + " Escape must close the sidebar and restore focus to the toggle", { ...s, restored });
  check(s.reachable === 0 && !s.threadInert, label + " after Escape the sidebar is unreachable again and the thread interactive", s);
  // Selecting the already-open session closes the sheet (does not leave it covering the chat).
  await open();
  await page.locator(".chat-session-link[aria-current=page]").click();
  await settleClosed();
  s = await state();
  check(!s.open && !s.threadInert && s.reachable === 0, label + " choosing the current chat must close the sheet and un-inert the thread", s);
  // New chat closes the sheet and leaves focus in the composer, not on a hidden sidebar button.
  await open();
  await page.getByRole("button", { name: "New chat", exact: true }).click();
  await settleClosed();
  s = await state();
  const focusInComposer = await page.evaluate(() => document.activeElement === document.querySelector(".chat-composer textarea"));
  check(!s.open && !s.threadInert && s.reachable === 0 && focusInComposer, label + " New chat must close the sheet and focus the composer", { ...s, focusInComposer });
}

// Model button next to Effort opens its own drawer; effort behaviour is retained.
async function checkModelButton(page, label, width, height) {
  const button = page.locator(".chat-model-button");
  check(await button.count() === 1, label + " .chat-model-button must exist");
  if (await button.count() !== 1) return;
  const placement = await page.evaluate(() => {
    const b = document.querySelector(".chat-model-button"), e = document.querySelector("#composer-effort");
    return { before: Boolean(b.compareDocumentPosition(e) & Node.DOCUMENT_POSITION_FOLLOWING), height: b.getBoundingClientRect().height };
  });
  check(placement.before && placement.height >= 44, label + " model button precedes Effort and is a 44px target", placement);
  check(await page.locator("#composer-effort").inputValue() === "high", label + " effort value retained");
  // Keyboard path: WebKit does not focus a button on click, so there would be nothing to restore to.
  await button.focus();
  await page.keyboard.press("Enter");
  const drawer = page.getByRole("dialog", { name: "Model", exact: true });
  const filter = drawer.getByLabel("Filter models");
  await filter.waitFor({ timeout: 3000 });
  await settle(page);
  const modelTargets = await drawer.locator("select, input").evaluateAll((controls) => controls.map((el) => ({ label: el.getAttribute("aria-label"), height: el.getBoundingClientRect().height })));
  check(modelTargets.every((control) => control.height >= 44), label + " Model selects and inputs are 44px on touch", modelTargets);
  const box = await filter.boundingBox();
  check(box && box.y >= 0 && box.y + box.height <= height && box.x >= 0 && box.x + box.width <= width, label + " Model filter must be in view", box);
  await page.keyboard.press("Escape");
  await settle(page);
  check(await page.evaluate(() => document.activeElement?.classList.contains("chat-model-button")), label + " Escape from Model restores focus to the model button");
}

// Streaming while the user reads older content: position is kept and "Jump to latest" is offered.
async function checkStreaming(page, tailQueue, label) {
  const before = await page.locator(".chat-message").count();
  await page.evaluate(() => { document.querySelector(".chat-scroller").scrollTop = 0; });
  await settle(page);
  const top = await page.evaluate(() => document.querySelector(".chat-scroller").scrollTop);
  const reply = (id, text) => ({ session_id: mobileChat.session_id, busy: true, end: 99, messages: [{ uuid: id, sender: "assistant", ts: 1760001000,
    blocks: [{ type: "text", text }] }], live: { blocks: [{ type: "text", text: "streaming " + id }] } });
  tailQueue.push(reply("s1", "Streamed one"), reply("s2", "Streamed two"));
  try { await page.waitForFunction((n) => document.querySelectorAll(".chat-message").length > n, before, { timeout: 9000 }); }
  catch { check(false, label + " streamed message never arrived (fixture/poll problem)"); return; }
  await settle(page);
  const m = await page.evaluate(() => {
    const s = document.querySelector(".chat-scroller"), b = document.querySelector(".chat-latest"), c = document.querySelector(".chat-composer").getBoundingClientRect();
    const r = b.getBoundingClientRect();
    return { scrollTop: s.scrollTop, hidden: b.hidden || getComputedStyle(b).display === "none" || getComputedStyle(b).visibility === "hidden",
      top: r.top, bottom: r.bottom, composerTop: c.top, innerHeight, hit: document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === b };
  });
  check(Math.abs(m.scrollTop - top) <= 2, label + " streaming must not yank a scrolled-up reader", { before: top, after: m.scrollTop });
  check(!m.hidden && m.top >= 0 && m.bottom <= m.composerTop + 1 && m.bottom <= m.innerHeight && m.hit, label + " Jump to latest must be visible, unobstructed and above the composer", m);
  await page.locator(".chat-latest").click();
  await settle(page);
  const after = await page.evaluate(() => { const s = document.querySelector(".chat-scroller"); return { gap: s.scrollHeight - s.scrollTop - s.clientHeight, hidden: document.querySelector(".chat-latest").hidden }; });
  check(after.gap < 4 && after.hidden, label + " Jump to latest scrolls to the bottom and hides itself", after);
}

// Controllable visualViewport (EventTarget). Mock only; the page's own code does the reacting.
const visualViewportMock = () => {
  const listeners = { resize: new Set(), scroll: new Set() };
  const vv = new EventTarget(), values = { height: innerHeight, width: innerWidth, offsetTop: 0, offsetLeft: 0, scale: 1 };
  for (const key of Object.keys(values)) Object.defineProperty(vv, key, { get: () => values[key] });
  Object.defineProperty(vv, "pageTop", { get: () => values.offsetTop });
  Object.defineProperty(vv, "pageLeft", { get: () => 0 });
  const add = EventTarget.prototype.addEventListener, remove = EventTarget.prototype.removeEventListener;
  vv.addEventListener = function (type, fn, options) { listeners[type]?.add(fn); return add.call(this, type, fn, options); };
  vv.removeEventListener = function (type, fn, options) { listeners[type]?.delete(fn); return remove.call(this, type, fn, options); };
  Object.defineProperty(window, "visualViewport", { configurable: true, get: () => vv });
  window.__vv = { set(patch, types) { Object.assign(values, patch); for (const type of types) vv.dispatchEvent(new Event(type)); },
    count: () => ({ resize: listeners.resize.size, scroll: listeners.scroll.size }) };
};
async function checkVisualViewport(browser, engineName, width, height, shrunk) {
  const label = `${engineName} visualViewport ${width}x${height}->${shrunk}`;
  const { context, page } = await openChat(browser, width, height, "light", visualViewportMock);
  try {
    const fits = async (top, what) => {
      await page.locator(".chat-composer textarea").focus();
      await settle(page);
      const g = await page.evaluate(() => {
        const c = document.querySelector(".chat-composer").getBoundingClientRect(), t = document.querySelector(".chat-composer textarea").getBoundingClientRect();
        return { top: c.top, bottom: c.bottom, taBottom: t.bottom, scroller: document.querySelector(".chat-scroller").clientHeight, innerHeight };
      });
      check(g.innerHeight === height, label + " layout height must stay unchanged (test premise)", g);
      check(g.bottom <= top + shrunk + 1 && g.taBottom <= top + shrunk + 1 && g.top >= top - 1, label + " composer must sit inside the visual viewport " + what, g);
      check(g.scroller > 0, label + " scroller positive inside the smaller visual viewport " + what, g);
    };
    const counts = () => page.evaluate(() => window.__vv.count());
    const mounted = await counts();
    check(mounted.resize >= 1, label + " chat must listen to visualViewport resize", mounted);
    await page.evaluate((h) => window.__vv.set({ height: h, offsetTop: 0 }, ["resize"]), shrunk);
    await settle(page);
    await fits(0, "after resize");
    await page.evaluate((h) => window.__vv.set({ height: h, offsetTop: 120 }, ["scroll"]), shrunk);
    await settle(page);
    await fits(120, "after scroll offset");
    await page.evaluate((h) => window.__vv.set({ height: h, offsetTop: 0 }, ["resize", "scroll"]), height);
    await settle(page);
    // With the keyboard closed the real #bottom-nav (56px under 900px wide, 0 when <= 500px tall) is back.
    const { restored, navH } = await page.evaluate(() => ({ restored: document.querySelector(".chat-composer").getBoundingClientRect().bottom,
      navH: document.getElementById("bottom-nav")?.offsetHeight || 0 }));
    check(restored > height - navH - 4 && restored <= height - navH + 0.5, label + " composer must return to the layout bottom when the keyboard closes", restored);
    // Navigation cleanup: no listeners, no leftover root state, later events inert.
    await page.evaluate(() => { location.hash = "#/overview"; });
    await page.waitForFunction(() => !document.documentElement.classList.contains("chat-workspace"));
    await settle(page);
    const left = await counts(), styleBefore = await page.evaluate(() => document.documentElement.getAttribute("style") || "");
    check(left.resize === 0 && left.scroll === 0, label + " visualViewport listeners must be removed on unmount", left);
    check(!/viewport/.test(styleBefore), label + " no viewport variables left on <html> after leaving chat", styleBefore);
    await page.evaluate(() => window.__vv.set({ height: 300, offsetTop: 50 }, ["resize", "scroll"]));
    const styleAfter = await page.evaluate(() => document.documentElement.getAttribute("style") || "");
    check(styleAfter === styleBefore, label + " visualViewport events after leaving chat must not touch <html>", { styleBefore, styleAfter });
    await page.evaluate((h) => { window.__vv.set({ height: h, offsetTop: 0 }, ["resize", "scroll"]); location.hash = "#/chat?s=fixture"; }, height);
    await page.locator(".chat-message").first().waitFor();
    const remounted = await counts();
    check(remounted.resize === mounted.resize && remounted.scroll === mounted.scroll, label + " remount must not accumulate listeners", { mounted, remounted });
    await page.evaluate((h) => window.__vv.set({ height: h, offsetTop: 0 }, ["resize"]), shrunk);
    await settle(page);
    await fits(0, "after remount");
  } finally { await context.close(); }
}

async function checkBusyComposer375(browser, engineName) {
  const width = 375, height = 667, label = `${engineName} busy-composer 375x667`;
  const { context, page, tailQueue } = await openChat(browser, width, height, "light");
  try {
    const busyReply = { session_id: mobileChat.session_id, busy: true, end: 99, messages: [], live: { blocks: [{ type: "text", text: "working..." }] } };
    for (let i = 0; i < 8; i++) tailQueue.push(busyReply);
    const stopBtn = page.locator(".chat-compose-row .chat-stop");
    const steerBtn = page.getByRole("button", { name: "Send to running turn" });
    const ta = page.locator(".chat-composer textarea");
    try { await stopBtn.waitFor({ state: "visible", timeout: 4000 }); }
    catch { check(false, label + " Stop button must become visible while busy"); return; }
    check(await steerBtn.isVisible(), label + " Steer button must be visible while busy");
    check((await steerBtn.textContent()) === "Steer", label + " primary button must be labelled Steer while busy");
    await ta.fill("");
    check(await steerBtn.isDisabled(), label + " Steer must be disabled when composer is empty");
    await ta.fill("steer on 375px");
    check(await steerBtn.isEnabled(), label + " Steer must enable when composer has text");
    const m = await page.evaluate((width) => {
      const row = document.querySelector(".chat-compose-row");
      const controls = [...row.querySelectorAll("button, textarea")].filter((e) => !e.hidden && getComputedStyle(e).display !== "none");
      return {
        docWidth: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth),
        controls: controls.map((e) => {
          const r = e.getBoundingClientRect();
          return { label: e.getAttribute("aria-label") || e.textContent || e.tagName, left: r.left, right: r.right, width: Math.round(r.width), height: Math.round(r.height) };
        }),
      };
    }, width);
    check(m.docWidth <= width + 1, label + " 375px busy composer must not overflow horizontally", { docWidth: m.docWidth, width });
    check(m.controls.length === 4, label + " 375px busy composer row must show Attach, textarea, Steer, Stop", m.controls);
    for (const c of m.controls) {
      check(c.width >= 44 && c.height >= 44, label + " 375px busy control must be >=44x44 touch target", c);
      check(c.left >= -0.5 && c.right <= width + 0.5, label + " 375px busy control must fit inside viewport", c);
    }
    await ta.fill("");
  } finally { await context.close(); }
}

// ---------------------------------------------------------------------------------------------
// Wide desktop regression checks (operator, 2026-11-01: at zoom 75% the conversation stayed a 760px
// reading column and a scaled visual viewport left a stale pinned shell height). Same real v2 UI
// + fixture APIs as above; the messages/composer width checks read the computed gutters instead of
// assuming --s4, and the zoom check drives the visualViewportMock so the page's own code reacts.
// ---------------------------------------------------------------------------------------------

// (a) The conversation must span the whole thread: messages fill the scroller minus its gutters,
// the compose row fills the composer content width, and a long user bubble reaches the right edge.
async function checkThreadWidth(browser, engineName, width, height) {
  const label = `${engineName} thread-width ${width}x${height}`;
  const { context, page } = await openChat(browser, width, height, "light");
  try {
    const m = await page.evaluate(() => {
      const pad = (el, side) => parseFloat(getComputedStyle(el)["padding" + side]) || 0;
      const scroller = document.querySelector(".chat-scroller"), messages = document.querySelector(".chat-messages");
      const composer = document.querySelector(".chat-composer"), row = document.querySelector(".chat-compose-row");
      const bubble = document.querySelector(".chat-message.is-user");
      return { scrollerWidth: scroller.clientWidth, gutter: pad(scroller, "Left") + pad(scroller, "Right"),
        messagesWidth: messages.getBoundingClientRect().width, messagesRight: messages.getBoundingClientRect().right,
        composerWidth: composer.clientWidth, composerPad: pad(composer, "Left") + pad(composer, "Right"),
        rowWidth: row.getBoundingClientRect().width,
        bubbleWidth: bubble ? bubble.getBoundingClientRect().width : null,
        bubbleRight: bubble ? bubble.getBoundingClientRect().right : null };
    });
    const threadContent = m.scrollerWidth - m.gutter, composerContent = m.composerWidth - m.composerPad;
    check(Math.abs(m.messagesWidth - threadContent) <= 2, label + " messages must span the scroller minus its gutters", m);
    check(Math.abs(m.rowWidth - composerContent) <= 2, label + " compose row must span the composer content width", m);
    check(m.bubbleRight !== null && Math.abs(m.bubbleRight - m.messagesRight) <= 2,
      label + " long user bubble must reach the messages right edge", m);
    console.log("[chat-wide] " + label + ": messages " + Math.round(m.messagesWidth) + "/" + Math.round(threadContent) +
      "px, row " + Math.round(m.rowWidth) + "/" + Math.round(composerContent) + "px, bubble " + Math.round(m.bubbleWidth || 0) + "px");
  } finally { await context.close(); }
}

// (b) A scaled visual viewport (browser/pinch zoom) must stop following the visual viewport so the
// shell tracks the layout viewport again, while compact keeps following innerHeight.
async function checkScaledViewport(browser, engineName) {
  const width = 1280, height = 800, label = `${engineName} scaled visualViewport 1280x800`;
  const { context, page } = await openChat(browser, width, height, "light", visualViewportMock);
  try {
    const state = () => page.evaluate(() => {
      const root = document.documentElement, shell = document.querySelector(".shell");
      return { style: root.getAttribute("style") || "", shellBottom: shell.getBoundingClientRect().bottom,
        composerBottom: document.querySelector(".chat-composer").getBoundingClientRect().bottom,
        compact: root.classList.contains("chat-compact"), innerHeight };
    });
    await page.evaluate((h) => window.__vv.set({ height: h, offsetTop: 0, scale: 1 }, ["resize"]), 600);
    await settle(page);
    let s = await state();
    check(Math.abs(s.composerBottom - 600) <= 1, label + " at scale 1 the composer must still sit at the 600px visual viewport", s);
    await page.evaluate((h) => window.__vv.set({ height: h, offsetTop: 0, scale: 1 }, ["resize"]), 400);
    await settle(page);
    s = await state();
    check(s.compact, label + " a 400px visual viewport must enable chat-compact (premise)", s);
    await page.evaluate(() => window.__vv.set({ height: 480, scale: 1.25 }, ["resize"]));
    await settle(page);
    s = await state();
    check(Math.abs(s.shellBottom - s.innerHeight) <= 1, label + " scaled shell must span the real layout viewport again", s);
    check(Math.abs(s.composerBottom - s.innerHeight) <= 1, label + " scaled composer must sit at the real layout bottom", s);
    check(!s.compact, label + " compact must follow window.innerHeight (800) while scaled, not the scaled height (480)", s);
  } finally { await context.close(); }
}

// (c) The SantaWork desktop app zooms the whole dashboard with CSS zoom on <html> (0.5…2.0). A zoom change
// resizes <html> but fires no window resize, and zoom scales every px length (and the 100dvh
// fallback), so the shell must be recomputed from a root ResizeObserver with values pre-divided by
// the zoom to land on the real window edges.
async function checkRootZoom(browser, engineName) {
  const width = 1280, height = 800, label = `${engineName} root-zoom 1280x800`;
  const { context, page } = await openChat(browser, width, height, "light", visualViewportMock);
  try {
    const geometry = () => page.evaluate(() => {
      const bottom = (sel) => document.querySelector(sel).getBoundingClientRect().bottom;
      return { shell: bottom(".shell"), composer: bottom(".chat-composer"), sidebar: bottom(".chat-sidebar"), innerHeight };
    });
    // Reads <html>'s style attribute without the zoom declaration the test itself set.
    const styleSansZoom = () => page.evaluate(() => {
      const html = document.documentElement, zoom = html.style.getPropertyValue("zoom");
      html.style.removeProperty("zoom");
      const rest = html.getAttribute("style") || "";
      if (zoom) html.style.setProperty("zoom", zoom);
      return rest;
    });
    // The page's own observer cannot be reached from the test, so a probe observer on <html> counts
    // the same notifications: the shell is position:fixed, so exactly one callback per zoom change
    // proves the recomputation cannot loop.
    await page.evaluate(() => {
      window.__zoomCallbacks = 0;
      window.__zoomProbe = new ResizeObserver(() => { window.__zoomCallbacks++; });
      window.__zoomProbe.observe(document.documentElement);
    });
    await settle(page); // absorb the probe's initial observation notification
    await page.evaluate(() => { window.__zoomCallbacks = 0; document.documentElement.style.zoom = "0.75"; });
    await settle(page);
    await page.waitForTimeout(150);
    const callbacks075 = await page.evaluate(() => window.__zoomCallbacks);
    check(callbacks075 === 1, label + " one zoom change must fire exactly one <html> resize callback (no observer loop)", callbacks075);
    let g = await geometry();
    check(Math.abs(g.shell - g.innerHeight) <= 1, label + " zoom 0.75 shell must still reach the window bottom", g);
    check(Math.abs(g.composer - g.innerHeight) <= 1, label + " zoom 0.75 composer must still reach the window bottom", g);
    check(Math.abs(g.sidebar - g.innerHeight) <= 2, label + " zoom 0.75 sidebar must still reach the window bottom", g);
    await page.evaluate(() => { window.__zoomCallbacks = 0; document.documentElement.style.zoom = "1.25"; });
    await settle(page);
    await page.waitForTimeout(150);
    const callbacks125 = await page.evaluate(() => window.__zoomCallbacks);
    check(callbacks125 === 1, label + " zoom 1.25 must fire exactly one <html> resize callback (no observer loop)", callbacks125);
    g = await geometry();
    check(Math.abs(g.shell - g.innerHeight) <= 1, label + " zoom 1.25 shell must not overshoot the window", g);
    check(Math.abs(g.composer - g.innerHeight) <= 1, label + " zoom 1.25 composer must not fall below the window", g);
    check(Math.abs(g.sidebar - g.innerHeight) <= 2, label + " zoom 1.25 sidebar must not fall below the window", g);
    await page.evaluate(() => { document.documentElement.style.zoom = ""; });
    await settle(page);
    g = await geometry();
    check(Math.abs(g.shell - g.innerHeight) <= 1, label + " clearing the zoom must restore the shell", g);
    check(Math.abs(g.composer - g.innerHeight) <= 1, label + " clearing the zoom must restore the composer", g);
    check(Math.abs(g.sidebar - g.innerHeight) <= 2, label + " clearing the zoom must restore the sidebar", g);
    // A keyboard-height visual viewport must still be followed while a root zoom is active.
    await page.evaluate(() => { document.documentElement.style.zoom = "0.75"; window.__vv.set({ height: 600, scale: 1 }, ["resize"]); });
    await settle(page);
    g = await geometry();
    check(Math.abs(g.composer - 600) <= 1, label + " keyboard resize must still be followed under root zoom", g);
    // Leaving the chat must fully detach: a later root zoom change touches nothing on <html>.
    await page.evaluate(() => { document.documentElement.style.zoom = ""; location.hash = "#/overview"; });
    await page.waitForFunction(() => !document.documentElement.classList.contains("chat-workspace"));
    await settle(page);
    const styleBefore = await styleSansZoom();
    check(!/chat-viewport-/.test(styleBefore), label + " leaving the chat must clear the pinned viewport custom properties", styleBefore);
    await page.evaluate(() => { document.documentElement.style.zoom = "1.5"; });
    await settle(page);
    await page.waitForTimeout(150);
    const styleAfter = await styleSansZoom();
    check(styleAfter === styleBefore, label + " a zoom change after leaving the chat must not touch <html> style", { styleBefore, styleAfter });
  } finally { await context.close(); }
}

async function wideLayout() {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch({ headless: true });
    try {
      for (const [width, height] of [[1280, 800], [2200, 1300]]) {
        const label = `${engine.name()} thread-width ${width}x${height}`;
        await guarded(label, () => checkThreadWidth(browser, engine.name(), width, height), "chat-wide");
      }
      await guarded(engine.name() + " scaled visualViewport 1280x800", () => checkScaledViewport(browser, engine.name()), "chat-wide");
    } finally { await browser.close(); }
  }
}

async function guarded(label, fn, prefix = "mobile-polish") {
  const before = failures.length;
  try { await fn(); } catch (error) { failures.push(label + " threw :: " + String(error.message).split("\n")[0]); }
  console.log("[" + prefix + "] " + label + ": " + (failures.length === before ? "ok" : (failures.length - before) + " failing check(s)"));
}
async function rootZoomLayout() {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch({ headless: true });
    try {
      await guarded(engine.name() + " root-zoom 1280x800", () => checkRootZoom(browser, engine.name()), "root-zoom");
    } finally { await browser.close(); }
  }
}
async function mobilePolish() {
  for (const engine of [chromium, webkit]) {
    const browser = await engine.launch({ headless: true });
    try {
      for (const scheme of ["light", "dark"]) {
        for (const [width, height, kind] of [...portraits, ...landscapes]) {
          const label = `${engine.name()} ${scheme} ${kind} ${width}x${height}`;
          await guarded(label, async () => {
            const { context, page, tailQueue } = await openChat(browser, width, height, scheme);
            try {
              await checkContent(page, label, width);
              await checkMarkdownSafety(page, label);
              await checkComposer(page, label, width, height);
              if (scheme === "light" && kind !== "landscape-short") await checkAttachment(page, label);
              if (width > height) await checkTouchTargets(page, label, width, height);
              if (scheme === "light" && (kind === "portrait" || kind === "landscape")) await checkStreaming(page, tailQueue, label);
              // Model button before the sidebar: the sidebar check ends by switching to a new chat.
              if (scheme === "light" && kind !== "landscape-short" && kind !== "portrait-reduced") await checkModelButton(page, label, width, height);
              if (scheme === "light") await checkSidebar(page, label, engine.name());
            } finally { await context.close(); }
          });
        }
      }
      await guarded(engine.name() + " busy-composer 375x667", () => checkBusyComposer375(browser, engine.name()));
      await guarded(engine.name() + " vv portrait", () => checkVisualViewport(browser, engine.name(), 390, 844, 500));
      await guarded(engine.name() + " vv landscape", () => checkVisualViewport(browser, engine.name(), 956, 440, 260));
    } finally { await browser.close(); }
  }
}

(async () => {
  let legacyError = null;
  try { await legacyLayout(); } catch (error) { legacyError = error; }
  await mobilePolish();
  await wideLayout();
  await rootZoomLayout();
  if (legacyError) { console.error("LEGACY LAYOUT CHECKS FAILED", legacyError); process.exitCode = 1; }
  if (failures.length) {
    console.error(failures.length + " mobile polish check(s) failed:\n" + failures.map((f) => " - " + f).join("\n"));
    process.exitCode = 1;
  } else console.log("mobile polish checks passed");
})().catch((error) => { console.error(error); process.exitCode = 1; });

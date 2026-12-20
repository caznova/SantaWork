/* Tab type: workspace — sessions, transcript, and conversation controls.
 * The shell owns routing, API JSON, polling, freshness, and common states; this tab owns chat state.
 */
(function () {
"use strict";

const API = "/api/svc/chat/";
const GOALS_API = "/api/svc/goals/";
const GOAL_POLL_MS = 5000;
const DRAFT_KEY = "santa.v2.chat.draft.";
const MAX_HISTORY = 80;
const MAX_ATTACHMENTS = 10;
const MAX_FILE_BYTES = 20 * 1024 * 1024;
const MAX_TOTAL_BYTES = 50 * 1024 * 1024;
const IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);
const DEFAULT_MODE = "bypassPermissions";
const LAST_CWD = "santa.v2.chat.cwd";
const LAST_MODEL = "santa.v2.chat.model";
const LAST_MODE = "santa.v2.chat.mode";
const LAST_EFFORT = "santa.v2.chat.effort";
const EFFORTS = ["", "low", "medium", "high", "xhigh", "max"];

function fileSize(bytes) { return V2.fmt.bytes(bytes); }
function shortPath(path, home) { return home && path.startsWith(home + "/") ? "~" + path.slice(home.length) : path; }
function isOffline(error) { return !navigator.onLine || error.status === 0 || error.status === 502; }
function validUploadUrl(url) { return typeof url === "string" && url.startsWith("/api/svc/chat/upload?"); }
function copyText(text, fallback) {
  if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(text).catch(() => { fallback?.focus(); fallback?.select?.(); throw new Error("Select and copy the text manually"); });
  fallback?.focus(); fallback?.select?.();
  return Promise.reject(new Error("Select and copy the text manually"));
}
function summaryInput(input) {
  if (typeof input === "string") return input.replace(/\s+/g, " ").slice(0, 80);
  if (!input || typeof input !== "object") return "";
  const value = input.description || input.command || input.file_path || input.pattern || input.prompt || input.query || input.message || input.path;
  return String(value || JSON.stringify(input)).replace(/\s+/g, " ").slice(0, 80);
}
function safeTimestamp(ts) {
  if (typeof ts === "number") return ts;
  const n = Date.parse(ts);
  return Number.isNaN(n) ? null : n / 1000;
}
function isOwnMessage(msg) {
  return msg?.sender === "user" && !msg.meta && (msg.blocks || []).some((block) =>
    (block.type === "text" && block.text?.trim()) || block.type === "image" || block.type === "file");
}
// The pending items one transcript message stands for. Inputs queued after a turn's result are merged by the
// server into ONE user message (prompts joined in acceptance order), so every pending prompt found in order in
// the message text belongs to it; a single steer or send still matches exactly as before.
function mergeable(item) { return item.queued || item.awaiting; }
function claimPending(msg, pending) {
  if (!isOwnMessage(msg)) return [];
  const text = msg.blocks.filter((block) => block.type === "text" && block.text).map((block) => block.text).join("\n");
  const claimed = [];
  let cursor = 0;
  for (const item of pending) {
    if (item.dropped) continue;  // the server dropped it before any process took it: it can never be echoed
    // Only queued inputs are merged (one whose POST is still in flight may be one); others stay one per message.
    if (claimed.length && !(mergeable(claimed[0]) && mergeable(item))) continue;
    if (!item.prompt && !msg.blocks.some((block) => block.type === "file" || block.type === "image")) continue;
    const at = text.indexOf(item.prompt, cursor);
    if (at === -1) continue;
    claimed.push(item);
    cursor = at + item.prompt.length;
  }
  return claimed;
}
const STEER_QUEUED = "queued — delivered at next tool step (or after current reply)";
const STEER_INTERRUPTING = "interrupting — sending now";
const FOLLOWUP_QUEUED = "queued — sends when this turn ends";
// Tooltip on the Steer button while a turn runs: Approach A interrupts immediately, Alt+Enter only queues.
const STEER_HINT = "Interrupt current turn and steer immediately (Alt+Enter to queue)";
// A steer is delivered only when the tail's ack counter reached its seq for the same process pid.
function steerAcked(item) {
  const input = view?.input;
  if (input && item.seq != null && item.pid != null && input.pid === item.pid && Number(input.acked) >= item.seq) item.delivered = true;
  return Boolean(item.delivered);
}
// One label for a pending bubble (pending=true) or for a transcript message that adopted it.
function itemLabel(item, pending) {
  if (item.dropped) return "unconfirmed";  // Stop or a failed follow-up dropped it: no later ack can apply
  if (steerAcked(item)) return "delivered";
  if (item.unconfirmed) return "unconfirmed";
  // Accepted for the follow-up turn; the server has not written it to a process yet.
  if (item.queued && item.seq == null) return view.busy || view.sending ? FOLLOWUP_QUEUED : "unconfirmed";
  if (!item.steer && !item.queued) return view.sending ? "sending" : "running";
  // Written to the follow-up process (pid/seq known); delivered once that process replays it.
  if (item.queued) return view.busy || view.sending ? "sent" : "unconfirmed";
  if (item.seq == null) return pending ? (view.sending ? "sending" : "steer sent") : "Steer";
  if (!view.busy && !view.sending) return "unconfirmed";
  // Approach A: an interrupting steer runs now — still unacked until the tail reaches its seq.
  return item.interrupted || (item.steer && item.interrupt) ? STEER_INTERRUPTING : STEER_QUEUED;
}
function pendingLabel(item) { return itemLabel(item, true); }
function groupLabel(items) {
  const labels = items.map((item) => itemLabel(item, false));
  if (labels.every((label) => label === "delivered")) return "delivered";
  if (labels.includes("unconfirmed")) return "unconfirmed";
  return labels.find((label) => label !== "delivered");
}
function adoptPending(msg, items) {
  // Keep every correlation (seq/pid/queued id) on the transcript message that replaced the pending bubbles.
  msg.pendingItems = (msg.pendingItems || []).concat(items);
}
// Map /tail follow-up records (and Stop's dropped ids) onto the queued items; returns the newly dropped ones.
function applyFollowups(state) {
  const dropped = [];
  for (const item of state.queuedItems) {
    if (item.delivered || item.dropped) continue;
    const rec = state.followups.get(item.queuedId);
    if (rec && rec.input_pid != null && rec.input_seq != null) { item.pid = rec.input_pid; item.seq = rec.input_seq; }
    if (rec?.status === "delivered") item.delivered = true;
    if (!item.delivered && !item.dropped && (rec?.status === "dropped" || state.droppedIds.has(item.queuedId))) {
      item.dropped = true;
      item.unconfirmed = true;
      dropped.push(item);
    }
  }
  state.queuedItems = state.queuedItems.filter((item) => !item.delivered && !item.dropped);
  if (dropped.length) restoreDropped(state, dropped);
  return dropped;
}
// A dropped queued input never ran: give its text and files back, but never over a draft the user started since.
function restoreDropped(state, items) {
  const count = items.length + (items.length === 1 ? " queued message was" : " queued messages were");
  const text = items.map((item) => item.prompt).filter(Boolean).join("\n\n");
  const files = items.flatMap((item) => item.attachments);
  // Still showing what was just sent (the drop beat the POST response, which clears it): not a new draft.
  const current = state.composer.value.trim();
  const unchanged = (!current || items.some((item) => item.prompt.trim() === current) || current === text.trim()) &&
    state.attachments.every((a) => files.includes(a));
  if (!unchanged) {
    state.ctx.toast(count + " not sent. Your new draft was kept.", { kind: "info" });
    return;
  }
  state.composer.value = text;
  remember(draftKey(state.sid), state.composer.value);
  state.attachments = files;
  state.attachmentBySession.set(state.sid || "new", state.attachments);
  renderAttachments(); sizeComposer();
  state.ctx.toast(count + " not sent and returned to the composer.", { kind: "info" });
}
// Pending/queued bubbles survive switching pages, chats, or reloading: stashed per session while away.
const pendingBySession = new Map();
function livePendingItem(item) { return !item.delivered && !item.dropped && !item.unconfirmed; }
function stashPending(state) {
  const key = state.sid || "new";
  const live = state.pending.filter(livePendingItem);
  if (live.length) pendingBySession.set(key, live);
  else pendingBySession.delete(key);
}
function restorePending(state, sid) {
  const restored = (pendingBySession.get(sid || "new") || []).filter(livePendingItem);
  state.pending = restored.slice();
  state.queuedItems = restored.filter((item) => item.queued);
}
// /tail knows the inputs a fresh page has never seen: adopt them as pending bubbles (deduped against the
// local list and the transcript), and drop adopted ones once the server reports them acked/gone.
function hydratePendingInputs(state, data) {
  const keyOf = (item) => item.queuedId ? "q:" + item.queuedId
    : (item.pid != null && item.seq != null ? "s:" + item.pid + ":" + item.seq : null);
  const server = data.pending_inputs.filter((rec) => rec && (rec.kind === "steer" || (rec.kind === "followup" && rec.id)));
  const listed = new Set(server.map((rec) => rec.kind === "followup" ? "q:" + rec.id : "s:" + rec.input_pid + ":" + rec.input_seq));
  const tracked = new Set();
  for (const item of [...state.pending, ...state.queuedItems]) { const key = keyOf(item); if (key) tracked.add(key); }
  for (const msg of state.entries) for (const item of msg.pendingItems || []) { const key = keyOf(item); if (key) tracked.add(key); }
  let changed = false;
  const live = [];
  for (const item of state.pending) {
    if (!item.fromServer) { live.push(item); continue; }
    const rec = item.queuedId ? state.followups.get(item.queuedId) : null;
    const gone = item.dropped || item.delivered || steerAcked(item) ||
      (item.queued && (state.droppedIds.has(item.queuedId) || rec?.status === "delivered" || rec?.status === "dropped")) ||
      (!listed.has(keyOf(item)) && !data.busy);
    if (gone) { state.queuedItems = state.queuedItems.filter((q) => q !== item); changed = true; continue; }
    live.push(item);
  }
  state.pending = live;
  const fresh = [];
  for (const rec of server) {
    const key = rec.kind === "followup" ? "q:" + rec.id : "s:" + rec.input_pid + ":" + rec.input_seq;
    if (tracked.has(key)) continue;
    tracked.add(key);
    const item = { prompt: rec.prompt || "", attachments: [], fromServer: true, unconfirmed: false,
      steer: rec.kind === "steer", queued: rec.kind === "followup", queuedId: rec.id || null,
      pid: rec.input_pid ?? null, seq: rec.input_seq ?? null, interrupted: Boolean(rec.interrupted),
      interrupt: Boolean(rec.interrupted), awaiting: false, delivered: false, dropped: false };
    state.pending.push(item);
    if (item.queued) state.queuedItems.push(item);
    fresh.push(item);
    changed = true;
  }
  for (const item of state.pending) {
    if (item.queued && item.queuedId && !state.queuedItems.includes(item)) { state.queuedItems.push(item); changed = true; }
  }
  // The echo may already be in the transcript: hand the bubble to that row instead of doubling it.
  for (const msg of state.entries) {
    if (!fresh.length) break;
    const claimed = claimPending(msg, fresh);
    if (!claimed.length) continue;
    adoptPending(msg, claimed);
    for (const item of claimed) fresh.splice(fresh.indexOf(item), 1);
    state.pending = state.pending.filter((item) => !claimed.includes(item));
    changed = true;
  }
  return changed;
}
function taskTarget(child, sessionId) {
  if (child.node_id) return child.node_id;
  return child.kind === "subagent" ? sessionId + "|" + (child.agent_id || child.id)
    : "worker:" + (child.pipeline_id || "") + ":" + child.id;
}
function chatStatus(state, label) { return V2.ui.status(state, label); }

function node(tag, attrs, ...children) {
  const result = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") result.className = value;
    else if (key === "text") result.textContent = value;
    else if (key === "onClick") result.addEventListener("click", value);
    else if (value != null) result.setAttribute(key, value);
  }
  result.append(...children.filter((child) => child != null));
  return result;
}
function nodeKey(key) { return V2.meshViewNode ? ("mesh." + V2.meshViewNode + "." + key) : key; }
function stored(key) { try { return localStorage.getItem(nodeKey(key)); } catch { return null; } }
function remember(key, value) { try { localStorage.setItem(nodeKey(key), value); } catch { /* private mode */ } }
function draftKey(sid) { return DRAFT_KEY + (sid || "new"); }
function labelFor(chat) { return chat ? (chat.title || "Untitled chat") : "New chat"; }
function projectFor(chat) { return chat && !chat.no_project ? (chat.project || chat.cwd || "Project") : "No project"; }

let view = null;
let generation = 0;

function setError(message) {
  if (!view) return;
  view.error.textContent = "";
  if (message) view.error.append(V2.ui.status("error", "Error"), node("span", { text: message }), node("button", {
    class: "btn sm", text: "Retry", onClick: () => { loadSessions().catch(() => {}); if (view.sid) loadHistory(view.sid); },
  }));
  view.error.hidden = !message;
}
function showConnection() {
  const state = view;
  if (!state) return;
  state.connection.textContent = "";
  const offline = !navigator.onLine || state.failures >= 3;
  const reconnecting = !offline && state.failures > 0;
  const label = offline ? "Offline" : reconnecting ? "Reconnecting" : state.latency == null ? "Online" : Math.round(state.latency) + " ms";
  state.connection.append(chatStatus(offline ? "error" : reconnecting ? "warn" : "ok", label));
  state.connection.title = "Last successful response: " + (state.lastGood ? V2.fmt.abs(state.lastGood) : "never");
}
function recordConnection(success, error) {
  if (!view) return;
  if (success || (error?.status && error.status < 500)) { view.failures = 0; view.lastGood = Date.now() / 1000; }
  else view.failures++;
  showConnection();
}
async function ping() {
  const state = view;
  if (!state) return;
  const start = performance.now();
  try {
    await V2.api.get(API + "ping");
    if (state !== view) return;
    state.latency = performance.now() - start;
    state.samples.push(state.latency);
    if (state.samples.length > 10) state.samples.shift();
    recordConnection(true);
  } catch (error) { if (state === view) { recordConnection(false, error); throw error; } }
}
function showConnectionDetails() {
  const state = view;
  if (!state) return;
  const avg = state.samples.length ? state.samples.reduce((a, b) => a + b, 0) / state.samples.length : null;
  const content = node("dl", { class: "chat-connection-details" });
  for (const [key, value] of [["Backend", V2.meshViewNode ? (location.origin + "/mesh-node/" + V2.meshViewNode) : location.origin], ["Last", state.latency == null ? "—" : Math.round(state.latency) + " ms"],
    ["Average (" + state.samples.length + "/10)", avg == null ? "—" : Math.round(avg) + " ms"],
    ["Last OK", state.lastGood ? V2.fmt.abs(state.lastGood) : "never"], ["Failures", String(state.failures)],
    ["Browser online", String(navigator.onLine)]]) content.append(node("dt", { text: key }), node("dd", { text: value }));
  state.connectionDrawer?.close();
  state.settings?.close();
  state.modelDrawer?.close();
  state.connectionDrawer = V2.ui.drawer({ title: "Chat connection", content, onClose: () => { state.connectionDrawer = null; } });
}
function updateHeader() {
  if (!view) return;
  const chatLabel = labelFor(view.chat);
  view.title.textContent = chatLabel;
  view.title.title = chatLabel;
  view.title.setAttribute("data-full-name", chatLabel);
  view.project.textContent = view.chat ? projectFor(view.chat) : (view.newCwd ? view.newCwd.split("/").filter(Boolean).pop() : "No project");
  view.status.textContent = "";
  const elapsed = view.startedAt ? " · " + V2.fmt.dur((Date.now() - view.startedAt) / 1000) : "";
  view.status.append(V2.ui.status(view.sending && !view.busy ? "running" : view.busy ? "running" : "idle",
    view.sending && !view.busy ? "Sending" : view.busy ? "Running" + elapsed : view.sid ? "Done" : "Ready"));
  const hasDraft = Boolean(view.composer.value.trim() || view.attachments.length);
  view.send.textContent = view.sending ? (view.busy ? "Steering…" : "Sending…") : view.busy ? "Steer" : "Send";
  if (view.busy) view.send.setAttribute("aria-label", "Send to running turn");
  else view.send.removeAttribute("aria-label");
  view.send.title = view.busy ? STEER_HINT : "";
  view.send.disabled = view.sending || view.stopping || view.readingFiles || view.effortSaving || !hasDraft;
  view.stop.hidden = !view.busy;
  view.stop.textContent = view.stopping ? "Stopping…" : "Stop";
  view.stop.disabled = !view.busy || view.stopping || !view.sid;
  const model = (view.sid ? view.chat?.model : view.newModel) || "Default";
  view.modelName.textContent = model;
  view.modelButton.title = "Model: " + model;
  view.modelButton.setAttribute("aria-label", "Model: " + model + " — choose model");
  for (const control of [view.effort, view.settingsEffort]) {
    if (!control) continue;
    control.value = view.sid ? (view.chat?.effort || "") : view.newEffort;
    control.disabled = view.busy || view.sending || view.effortSaving || Boolean(view.sid && !view.chat);
  }
}
function effortSelect() {
  const control = node("select", { class: "chat-effort", "aria-label": "Effort" });
  for (const value of EFFORTS) control.append(node("option", { value, text: value || "Default" }));
  control.addEventListener("change", () => saveEffort(control.value));
  return control;
}
async function saveEffort(value) {
  const state = view, token = generation, sid = state?.sid;
  if (!state || state.busy || state.sending || state.effortSaving || (sid && !state.chat)) return;
  state.effortSaving = true;
  updateHeader();
  try {
    if (sid) await V2.api.post(API + "settings", { session_id: sid, effort: value });
    if (state !== view || token !== generation) return;
    if (sid) state.chat.effort = value;
    else { state.newEffort = value; remember(LAST_EFFORT, value); }
  } catch (error) {
    if (state === view && token === generation) state.ctx.toast("Effort not saved: " + error.message, { kind: "error" });
  } finally {
    state.effortSaving = false;
    if (state === view) updateHeader();
  }
}
function showEmpty() {
  if (!view) return;
  view.messages.textContent = "";
  V2.ui.empty(view.messages, {
    title: view.sid ? "No messages yet" : "Start a conversation",
    body: view.sid ? "Messages will appear when this session writes a transcript." : "Choose a model below. Add a project in Settings, or start without one.",
    actionLabel: "Write a message", onAction: () => view?.composer.focus(),
  });
}
function renderInline(text, target) {
  const matcher = /(`[^`]+`|\*\*[^*]+\*\*|\[[^\]]+\]\(https?:\/\/[^\s)]+\)|https?:\/\/[^\s<>]+)/g;
  let cursor = 0, match;
  while ((match = matcher.exec(text))) {
    if (match.index > cursor) target.append(document.createTextNode(text.slice(cursor, match.index)));
    const wrapped = match[0];
    const link = /^\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)$/.exec(wrapped);
    if (link || /^https?:\/\//.test(wrapped)) {
      const href = link ? link[2] : wrapped.replace(/[.,;:!?\)\]]+$/, "");
      target.append(node("a", { href, title: href, text: link ? link[1] : href, target: "_blank", rel: "noopener noreferrer" }));
      if (!link && href.length < wrapped.length) target.append(document.createTextNode(wrapped.slice(href.length)));
    }
    else target.append(node(wrapped.startsWith("`") ? "code" : "strong", { text: wrapped.slice(wrapped.startsWith("`") ? 1 : 2, wrapped.startsWith("`") ? -1 : -2) }));
    cursor = matcher.lastIndex;
  }
  if (cursor < text.length) target.append(document.createTextNode(text.slice(cursor)));
}
function renderMarkdown(text) {
  const container = node("div", { class: "chat-markdown" });
  const lines = text.split("\n");
  let paragraph = [], list = null;
  function flush() {
    if (paragraph.length) { const p = node("p"); renderInline(paragraph.join(" "), p); container.append(p); paragraph = []; }
    list = null;
  }
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.trimStart().startsWith("```")) {
      flush();
      const language = line.trimStart().slice(3).trim() || "code";
      const code = [];
      while (++i < lines.length && !lines[i].trimStart().startsWith("```")) code.push(lines[i]);
      const pre = node("pre", { class: "chat-code", text: code.join("\n"), tabindex: "0" });
      const button = node("button", { class: "btn ghost sm", text: "Copy", onClick: () =>
        copyText(code.join("\n")).then(() => { button.textContent = "Copied"; }).catch(() => { button.textContent = "Select code to copy"; pre.focus(); }) });
      container.append(node("div", { class: "chat-code-wrap" }, node("div", { class: "chat-code-head" }, node("span", { class: "mono", text: language }), button), pre));
    } else if (line.includes("|") && /^\s*\|?\s*:?-{3,}:?\s*\|/.test(lines[i + 1] || "")) {
      flush();
      const cells = (row) => row.trim().replace(/^\||\|$/g, "").split(/(?<!\\)\|/).map((cell) => cell.trim().replace(/\\\|/g, "|"));
      const headers = cells(line), align = cells(lines[++i]);
      const table = node("table"), head = node("tr"), body = node("tbody");
      function cell(tag, text, column) {
        const result = node(tag, tag === "th" ? { scope: "col" } : {});
        renderInline(text, result);
        if (align[column]?.endsWith(":")) result.style.textAlign = align[column].startsWith(":") ? "center" : "right";
        return result;
      }
      headers.forEach((text, column) => head.append(cell("th", text, column)));
      while (i + 1 < lines.length && lines[i + 1].trim() && lines[i + 1].includes("|")) {
        const values = cells(lines[++i]), row = node("tr");
        headers.forEach((_, column) => row.append(cell("td", values[column] || "", column)));
        body.append(row);
      }
      table.append(node("thead", {}, head), body);
      container.append(node("div", { class: "chat-table-wrap", tabindex: "0", role: "region", "aria-label": "Message table — scroll horizontally" }, table));
    } else if (/^#{1,6}\s+/.test(line)) {
      flush(); const match = /^(#{1,6})\s+(.*)$/.exec(line);
      const heading = node("h" + match[1].length); renderInline(match[2], heading); container.append(heading);
    } else if (/^\s*(?:[-*]|\d+\.)\s+/.test(line)) {
      if (paragraph.length) flush();
      const ordered = /^\s*\d+\./.test(line);
      if (!list || list.tagName !== (ordered ? "OL" : "UL")) { list = node(ordered ? "ol" : "ul"); container.append(list); }
      const item = node("li"); renderInline(line.replace(/^\s*(?:[-*]|\d+\.)\s+/, ""), item); list.append(item);
    } else if (!line.trim()) { flush(); }
    else { if (list) list = null; paragraph.push(line); }
  }
  flush();
  return container;
}
function renderToolResult(block) {
  const wrap = node("div", { class: "chat-tool-result" });
  const output = node("pre", { text: (block.text || "").slice(0, 4000) + ((block.text || "").length > 4000 ? "…" : "") });
  wrap.append(output);
  if ((block.text || "").length > 4000) {
    const toggle = node("button", { class: "btn ghost sm", type: "button", text: "Show all (" + block.text.length + " characters)" });
    toggle.addEventListener("click", () => {
      const expanded = toggle.getAttribute("aria-expanded") !== "true";
      toggle.setAttribute("aria-expanded", String(expanded));
      toggle.textContent = expanded ? "Show less" : "Show all (" + block.text.length + " characters)";
      output.textContent = expanded ? block.text : block.text.slice(0, 4000) + "…";
    });
    wrap.append(toggle);
  }
  if (block.truncated) wrap.append(node("span", { class: "secondary", text: "Result truncated by server" }));
  return wrap;
}
function renderMessages() {
  if (!view) return;
  const { scroller, messages, entries } = view;
  const nearBottom = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 96;
  messages.textContent = "";
  const toolCards = new Map();
  const timeNodes = view.timeNodes = [];
  // Labels depend on busy/sending; remember what this render saw so an idle poll can skip rebuilding.
  view.renderedFlags = labelFlags(view);
  view.renderedLabels = view.pending.length > 0;
  if (!entries.length && !view.pending.length) showEmpty();
  for (const msg of entries) {
    if (!msg || !Array.isArray(msg.blocks)) continue;
    const row = node("article", { class: "chat-message " + (msg.sender === "user" ? "is-user" : "is-assistant") });
    let who = msg.meta ? "System note" : msg.sender === "user" ? "You" : "Boss";
    const tracked = (msg.pendingItems || []).filter((item) => item.steer || item.queued);
    if (msg.sender === "user" && !msg.meta && (msg.steer || tracked.length)) {
      if (tracked.length) view.renderedLabels = true;
      who += " · " + (tracked.length ? groupLabel(tracked) : "Steer");
    }
    if (msg.meta) {
      const detail = node("details", { class: "chat-detail chat-meta-note" });
      detail.append(node("summary", { text: "System note" }), node("pre", { text: msg.blocks.map((block) => block.text || "").join("\n") }));
      messages.append(detail);
      continue;
    }
    row.append(node("div", { class: "chat-message-meta", text: who }));
    for (const block of msg.blocks) {
      if (block.type === "text" && block.text) {
        if (msg.sender === "assistant") row.append(renderMarkdown(block.text));
        else row.append(node("div", { class: "chat-text", text: block.text }));
      }
      else if (block.type === "thinking") {
        const detail = node("details", { class: "chat-detail chat-thinking-block" });
        detail.open = view.expandThinking;
        detail.append(node("summary", { text: "Thinking" }), node("pre", { text: block.text || "Thinking hidden by model" }));
        row.append(detail);
      } else if (block.type === "tool_use") {
        const detail = node("details", { class: "chat-detail" });
        const hint = summaryInput(block.input);
        const toolState = node("span", { class: "chat-tool-state" }, chatStatus("idle", "Ready"));
        const summary = node("summary", {}, node("span", { class: "mono", text: block.name || "Tool" }),
          node("span", { class: "chat-tool-summary", text: hint ? " · " + hint : "" }), toolState);
        if (/^bash$/i.test(String(block.name || "")) && String(block.input?.command || "").includes("index.js") && String(block.input.command).includes(" run ")) {
          const jump = node("button", { class: "btn ghost sm", type: "button", text: "View in Swarm", onClick: (event) => {
            event.stopPropagation(); openSwarm(view.sid);
          } });
          summary.append(jump);
        }
        const result = node("div", { class: "chat-tool-result" });
        detail.append(summary, node("pre", { text: JSON.stringify(block.input || {}, null, 2) }), result);
        if (block.id) toolCards.set(block.id, { detail, result, toolState });
        row.append(detail);
      } else if (block.type === "tool_result") {
        const matched = toolCards.get(block.tool_use_id);
        const result = renderToolResult(block);
        if (matched) {
          matched.toolState.textContent = "";
          matched.toolState.append(chatStatus(block.is_error ? "error" : "ok", block.is_error ? "Error" : "Done"));
          matched.result.textContent = "";
          matched.result.append(result);
          if (block.is_error) matched.detail.classList.add("is-error");
        } else {
          const detail = node("details", { class: "chat-detail" });
          detail.append(node("summary", {}, chatStatus(block.is_error ? "error" : "ok", block.is_error ? "Tool error" : "Tool result")), result);
          row.append(detail);
        }
      }
    }
    if (msg.sender === "user") bubbleAttachments(row, msg.blocks.filter((b) => b.type === "image" || b.type === "file"));
    if (row.childElementCount > 1) {
      const timestamp = safeTimestamp(msg.ts);
      if (timestamp) {
        const time = node("time", {
          class: "chat-message-time", title: V2.fmt.abs(timestamp), text: " · " + V2.fmt.rel(timestamp), datetime: new Date(timestamp * 1000).toISOString(),
        });
        row.querySelector(".chat-message-meta").append(time);
        timeNodes.push({ time, timestamp });
      }
      messages.append(row);
    }
  }
  for (const item of view.pending) {
    const row = node("article", { class: "chat-message is-user chat-pending" },
      node("div", { class: "chat-message-meta", text: "You · " + pendingLabel(item) }), node("div", { class: "chat-text", text: item.prompt }));
    bubbleAttachments(row, item.attachments.map((a) => ({ type: IMAGE_TYPES.has(a.mime) ? "image" : "file",
      name: a.name, size: a.size, media_type: a.mime, data: a.data_base64 })));
    messages.append(row);
  }
  if (nearBottom) scroller.scrollTop = scroller.scrollHeight;
  view.latest.hidden = nearBottom;
}
function labelFlags(state) { return (state.busy ? 1 : 0) + (state.sending ? 2 : 0); }
// Keep relative timestamps current without rebuilding the transcript.
function refreshTimes(state) {
  for (const { time, timestamp } of state.timeNodes) {
    const text = " · " + V2.fmt.rel(timestamp);
    if (time.textContent !== text) time.textContent = text;
  }
}
function renderLive(blocks, busy) {
  const state = view;
  if (!state) return;
  const nearBottom = state.scroller.scrollHeight - state.scroller.scrollTop - state.scroller.clientHeight < 96;
  state.live.textContent = "";
  state.live.hidden = !busy || !blocks.length;
  if (state.live.hidden) return;
  state.live.append(node("div", { class: "chat-message-meta", text: "Boss · replying" }));
  for (const block of blocks) {
    if (block.type === "text" && block.text) state.live.append(renderMarkdown(block.text));
    else if (block.type === "thinking") {
      const detail = node("details", { class: "chat-detail chat-thinking-block" });
      detail.open = state.expandThinking;
      detail.append(node("summary", { text: "Thinking…" }), node("pre", { text: block.text || "Thinking hidden by model" }));
      state.live.append(detail);
    } else if (block.type === "tool_use") {
      const detail = node("details", { class: "chat-detail" });
      detail.append(node("summary", {}, chatStatus("running", "Calling " + (block.name || "tool"))),
        node("pre", { text: block.input_json || "" }));
      state.live.append(detail);
    }
  }
  if (nearBottom) state.scroller.scrollTop = state.scroller.scrollHeight;
  state.latest.hidden = nearBottom;
}
function setBusy(busy) {
  if (!view) return;
  view.busy = Boolean(busy);
  if (view.busy && !view.startedAt) view.startedAt = Date.now();
  if (!view.busy) view.startedAt = 0;
  updateHeader();
}
function renderProjectFilters() {
  const state = view;
  if (!state) return;
  state.projectChips.textContent = "";
  const counts = new Map();
  for (const session of state.sessions) {
    const key = session.no_project ? "__none__" : session.cwd;
    const previous = counts.get(key) || { label: projectFor(session), count: 0, updated: 0 };
    previous.count++; previous.updated = Math.max(previous.updated, session.updated || 0);
    counts.set(key, previous);
  }
  const items = [["all", "All", state.sessions.length], ["__none__", "No project", counts.get("__none__")?.count || 0],
    ...Array.from(counts.entries()).filter(([key]) => key && key !== "__none__").sort((a, b) => b[1].updated - a[1].updated)
      .map(([key, item]) => [key, item.label, item.count])];
  for (const [key, label, count] of items) {
    const button = node("button", { class: "btn ghost sm" + (state.projectFilter === key ? " is-selected" : ""),
      text: label + " " + count, title: key, "aria-pressed": String(state.projectFilter === key), onClick: () => {
        state.projectFilter = key;
        remember("santa.v2.chat.project", key);
        if (key !== "all") { state.newCwd = key === "__none__" ? "" : key; remember(LAST_CWD, state.newCwd || "__none__"); updateHeader(); }
        renderProjectFilters(); renderList();
      } });
    state.projectChips.append(button);
  }
}
// Everything the merged sidebar is built from; an unchanged signature means an identical DOM.
function directorySignature(state) {
  const local = new Set(state.sessions.map((chat) => chat.session_id));
  // The minute bucket keeps the rows' relative times honest: at most one rebuild a minute when idle.
  return JSON.stringify([Math.floor(Date.now() / 60000), state.busHost, state.sid, state.search.value.trim(), state.busFilters?.values,
    state.sessions.map((chat) => [chat.session_id, labelFor(chat), projectFor(chat), Boolean(chat.busy), chat.updated || chat.created]),
    state.directory.filter((session) => session.host === state.busHost && local.has(session.session_id))]);
}
function renderDirectoryList() {
  const state = view, agents = V2.agents;
  state.directorySig = directorySignature(state);
  const directory = new Map(state.directory.filter((session) => session.host === state.busHost)
    .map((session) => [session.session_id, session]));
  // Only the local chat registry grants composer access; the bus supplies metadata, not membership.
  const rows = state.sessions.map((chat) => ({
    address: state.busHost + "/" + chat.session_id, host: state.busHost,
    session_id: chat.session_id, name: labelFor(chat), role: "human", origin: "chat", project: projectFor(chat),
    state: chat.busy ? "busy" : "idle", last_seen: chat.updated || chat.created,
    ...directory.get(chat.session_id), localChat: chat,
  }));
  state.busFilters.update(rows);
  const selected = rows.filter((row) => agents.matches(row, state.busFilters.values, state.search.value.trim()));
  state.list.textContent = "";
  if (!selected.length) {
    V2.ui.empty(state.list, { title: "No matching sessions", body: "Change filters or show ended sessions.", actionLabel: "Clear filters",
      onAction: () => { state.search.value = ""; state.busFilters.clear(); } });
    return;
  }
  for (const host of [...new Set(selected.map((row) => row.host))].sort()) {
    state.list.append(node("h3", { class: "chat-project-group", text: agents.hostName(host) }));
    for (const session of selected.filter((row) => row.host === host)) {
      const chat = session.localChat;
      const row = node("div", { class: "chat-session" + (chat.session_id === state.sid ? " is-current" : "") });
      const link = node("a", { class: "chat-session-link", href: "#/chat?s=" + encodeURIComponent(chat.session_id), "data-address": session.address,
        "aria-current": chat.session_id === state.sid ? "page" : null },
        node("span", { class: "chat-session-title", text: session.name || session.title || session.session_id }),
        node("span", { class: "chat-session-sub", text: agents.hostName(host) + " · " + session.project }), agents.sessionMeta(session));
      link.addEventListener("click", (event) => {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
        event.preventDefault();
        selectSession(chat.session_id);
      });
      const options = node("button", { class: "btn ghost sm chat-session-options", type: "button", text: "Options", "aria-label": "Options for " + labelFor(chat) });
      options.addEventListener("click", () => V2.ui.menu(options, [
        { label: "Rename", onSelect: () => renameChat(chat) }, { label: "Delete", danger: true, onSelect: () => deleteChat(chat) },
      ]));
      row.append(link, options);
      state.list.append(row);
    }
  }
}
async function loadDirectory() {
  const state = view;
  if (!state || !V2.agents || state.busLoading) return;
  state.busLoading = true;
  try {
    const [directory, status] = await Promise.all([V2.api.get("/api/agents/sessions", { limit: 200 }), V2.api.get("/api/agents/status")]);
    if (state !== view) return;
    if (!status.configured || !status.enabled || directory.stale || !Array.isArray(directory.sessions)) throw new Error("Agent bus unavailable");
    const localIds = new Set(state.sessions.map((chat) => chat.session_id));
    const hosts = new Set(directory.sessions.filter((session) => localIds.has(session.session_id)).map((session) => session.host).filter(Boolean));
    const host = status.host || (hosts.size === 1 ? [...hosts][0] : null);
    if (!host) throw new Error("Local agent host unavailable");
    state.directory = directory.sessions;
    state.busHost = host;
    if (!state.busFilters) {
      state.busFilters = V2.agents.filters("santa.v2.chat.agentFilters", () => renderList());
      state.busControls.append(state.busFilters.root);
    }
    state.busControls.hidden = false; state.projectChips.hidden = true;
    // Do not replace a focused session link during background polling, nor rebuild an unchanged list.
    if (!state.list.contains(document.activeElement) && directorySignature(state) !== state.directorySig) renderList();
  } catch {
    if (state !== view) return;
    // Bus failure is deliberately silent: restore today's local list, not a chat error.
    const wasMerged = state.directory !== null;
    state.directory = null;
    state.busControls.hidden = true; state.projectChips.hidden = false;
    if (wasMerged && !state.list.contains(document.activeElement)) renderList();
  } finally { state.busLoading = false; }
}
function renderList() {
  if (!view) return;
  if (view.directory !== null && V2.agents) { renderDirectoryList(); return; }
  view.directorySig = null;
  view.list.textContent = "";
  const query = view.search.value.trim().toLowerCase();
  const sessions = view.sessions.filter((s) => {
    if (view.projectFilter === "__none__" && !s.no_project) return false;
    if (view.projectFilter && view.projectFilter !== "all" && view.projectFilter !== "__none__" && s.cwd !== view.projectFilter) return false;
    return [s.title, s.cwd].some((part) => String(part || "").toLowerCase().includes(query));
  });
  if (!sessions.length) {
    const filtered = query || view.projectFilter !== "all";
    V2.ui.empty(view.list, { title: filtered ? "No matching chats" : "No chats yet",
      body: query ? `No titles or paths match “${view.search.value.trim()}”.` : filtered ? "No conversations belong to this project." : "Send a message to start the first one.",
      ...(filtered ? { actionLabel: "Clear filters", onAction: () => { view.search.value = ""; view.projectFilter = "all"; renderProjectFilters(); renderList(); } } : {}) });
    return;
  }
  const grouped = view.projectFilter === "all" ? sessions.slice().sort((a, b) => {
    const left = a.no_project ? "" : projectFor(a);
    const right = b.no_project ? "" : projectFor(b);
    return left.localeCompare(right) || (b.updated || 0) - (a.updated || 0);
  }) : sessions;
  let lastGroup = null;
  for (const chat of grouped) {
    if (view.projectFilter === "all") {
      const group = projectFor(chat);
      if (group !== lastGroup) view.list.append(node("h3", { class: "chat-project-group", text: group }));
      lastGroup = group;
    }
    const row = node("div", { class: "chat-session" + (chat.session_id === view.sid ? " is-current" : "") });
    const link = node("a", { class: "chat-session-link", href: "#/chat?s=" + encodeURIComponent(chat.session_id),
      "aria-current": chat.session_id === view.sid ? "page" : null });
    const chatTitle = labelFor(chat);
    link.append(node("span", { class: "chat-session-title", title: chatTitle, "data-full-name": chatTitle, text: chatTitle }),
      node("span", { class: "chat-session-sub", text: projectFor(chat) + " · " + V2.fmt.rel(chat.updated || chat.created) }));
    if (chat.busy) link.append(V2.ui.status("running", "Running"));
    link.addEventListener("click", (event) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
      event.preventDefault();
      selectSession(chat.session_id);
    });
    const options = node("button", { class: "btn ghost sm chat-session-options", type: "button", text: "Options", "aria-label": "Options for " + labelFor(chat) });
    options.addEventListener("click", (event) => {
      event.preventDefault(); event.stopPropagation();
      V2.ui.menu(options, [
        { label: "Rename", onSelect: () => renameChat(chat) },
        { label: "Delete", danger: true, onSelect: () => deleteChat(chat) },
      ]);
    });
    row.append(link, options);
    view.list.append(row);
  }
}
async function loadSessions() {
  const state = view;
  if (!state) return;
  try {
    const data = await V2.api.get(API + "sessions");
    if (state !== view) return;
    state.sessions = data.sessions || [];
    state.listLoading.cancel();
    // Do not replace the focused sheet controls during a background poll.
    const navigating = state.sidebar.contains(document.activeElement);
    if (!navigating) renderProjectFilters();
    state.chat = state.sessions.find((s) => s.session_id === state.sid) || state.chat;
    // The merged list is rebuilt only when its inputs changed (the local list is small and shows relative times).
    const merged = state.directory !== null && V2.agents;
    if (!navigating && !(merged && directorySignature(state) === state.directorySig)) renderList();
    updateHeader();
    state.ctx.setFreshness(Date.now() / 1000);
    recordConnection(true);
    if (!state.initialized) {
      state.initialized = true;
      const target = state.ctx.params.s;
      if (target) selectSession(target, { fromLocation: true });
      else { state.sid = null; state.initializedSelection = true; }
    }
    // Start the bus only after local sessions have rendered; never await it here.
    if (!state.busPoll && V2.agents) state.busPoll = state.ctx.poll(loadDirectory, 5000);
  } catch (error) {
    if (state !== view) return;
    state.listLoading.cancel();
    setError("Couldn't load chats: " + error.message);
    recordConnection(false, error);
    state.ctx.setFreshness(state.lastGood || Date.now() / 1000, { stale: true });
    throw error;
  }
}
async function loadHistory(sid) {
  const state = view, token = generation;
  if (!state || !sid) return;
  const fetching = state.historyFetch = { sid, token };
  try {
    const data = await V2.api.get(API + "history", { session_id: sid, limit: MAX_HISTORY }).finally(() => {
      if (state.historyFetch === fetching) state.historyFetch = null;
    });
    if (state !== view || token !== generation) return;
    state.historyLoading?.cancel();
    recordConnection(true);
    state.entries = data.messages || [];
    for (const msg of state.entries) {
      if (!state.pending.length) break;
      const claimed = claimPending(msg, state.pending);
      if (!claimed.length) continue;
      adoptPending(msg, claimed);
      state.pending = state.pending.filter((item) => !claimed.includes(item));
    }
    state.offset = data.end || 0;
    // Only now may the tail poll run: before this its offset would be 0 and pull the whole transcript.
    state.historyReady = true;
    state.before = data.start;
    state.hasMore = Boolean(data.has_more);
    state.earlier.hidden = !state.hasMore;
    state.chat = { ...state.chat, cli: data.cli || state.chat?.cli, title: data.title || state.chat?.title, cwd: data.cwd || state.chat?.cwd,
      model: data.model ?? state.chat?.model, effort: data.effort ?? state.chat?.effort, permission_mode: data.permission_mode ?? state.chat?.permission_mode,
      session_id: data.session_id || sid };
    if (data.session_id && data.session_id !== sid) { state.sid = data.session_id; state.ctx.setParams({ s: data.session_id }, { replace: true }); }
    renderMessages(); updateHeader(); setError("");
    state.scroller.scrollTop = state.scroller.scrollHeight;
    await loadTail();
  } catch (error) {
    if (state !== view || token !== generation) return;
    state.historyLoading?.cancel();
    recordConnection(false, error);
    setError("Couldn't load chat history: " + error.message);
    // historyReady stays false: the tail never falls back to offset 0; the next poll retries the history.
    if (!state.historyReady) return false;
  }
}
function loadTail() {
  const state = view, sid = state?.sid, token = generation;
  if (!state || !sid) return Promise.resolve();
  if (!state.historyReady) {
    // The history fetch owns the offset. While it is in flight do nothing; after a failure retry it (bounded
    // by MAX_HISTORY) and report the failure so the poller backs off.
    if (state.historyFetch) return Promise.resolve();
    return loadHistory(sid).then((ok) => { if (ok === false) throw new Error("chat history unavailable"); });
  }
  // One tail request per session at a time: overlapping callers share the request already in flight.
  const running = state.tailRun;
  if (running && running.sid === sid && running.token === token) return running.promise;
  const run = { sid, token, promise: null };
  state.tailRun = run;
  run.promise = fetchTail(state, sid, token).finally(() => { if (state.tailRun === run) state.tailRun = null; });
  return run.promise;
}
async function fetchTail(state, sid, token) {
  try {
    const data = await V2.api.get(API + "tail", { session_id: sid, offset: state.offset });
    if (state !== view || token !== generation) return;
    if (data.session_id && data.session_id !== sid) {
      state.historyReady = false;
      state.sid = data.session_id;
      state.ctx.setParams({ s: data.session_id }, { replace: true });
      await loadHistory(data.session_id);
      return;
    }
    recordConnection(true);
    loadGoal(false);
    const wasBusy = state.busy;
    setBusy(data.busy);
    // Rebuild the transcript DOM at most once per poll, and only when something it shows has changed.
    let dirty = state.renderedLabels && state.renderedFlags !== labelFlags(state);
    if (data.messages?.length) {
      const seen = new Set(state.entries.map((m) => m.uuid).filter(Boolean));
      for (const msg of data.messages) {
        if (msg.uuid && seen.has(msg.uuid)) continue;
        state.entries.push(msg);
        dirty = true;
        if (state.pending.length && isOwnMessage(msg)) {
          const claimed = claimPending(msg, state.pending);
          if (claimed.length) {
            adoptPending(msg, claimed);
            state.pending = state.pending.filter((item) => !claimed.includes(item));
          }
        }
      }
    }
    if (data.inputs_acked != null || data.input_pid != null) {
      const prev = state.input;
      state.input = { sent: data.inputs_sent, acked: data.inputs_acked, pid: data.input_pid };
      if (!prev || prev.acked !== state.input.acked || prev.pid !== state.input.pid) dirty = true;
    }
    if (Array.isArray(data.followup_inputs)) {
      // Kept even before the /steer or /send response names its queued_id (the tail can win that race).
      for (const rec of data.followup_inputs) if (rec?.id) state.followups.set(rec.id, rec);
      // The tail always sends this array; only a change to a tracked item's state is worth a re-render.
      const tracked = state.queuedItems.slice();
      const snapshot = () => tracked.map((item) => [item.pid, item.seq, Boolean(item.delivered), Boolean(item.dropped)].join(":")).join("|");
      const before = snapshot();
      if (applyFollowups(state).length || snapshot() !== before) dirty = true;
    }
    if (!data.busy && state.pending.length && (data.result || data.error)) {
      // Never silently drop a bubble the transcript has not echoed; keep it, labelled unconfirmed.
      for (const item of state.pending) {
        if (state.sending || item.unconfirmed || steerAcked(item)) continue;
        item.unconfirmed = true;
        dirty = true;
      }
    }
    if (Array.isArray(data.pending_inputs) && hydratePendingInputs(state, data)) dirty = true;
    if (dirty) renderMessages(); else refreshTimes(state);
    state.offset = data.end ?? state.offset;
    renderLive(data.live?.blocks || [], Boolean(data.busy));
    if (data.error) {
      renderTurnFooter(null, data.error);
      setError("Turn failed: " + data.error + ". Check the transcript before retrying to avoid a duplicate turn.");
    } else if (wasBusy && !data.busy) {
      renderTurnFooter(data.result || {}, null);
      loadSessions().catch(() => {});
    }
    state.ctx.setFreshness(Date.now() / 1000);
  } catch (error) {
    if (state !== view || token !== generation) return;
    recordConnection(false, error);
    setError((isOffline(error) ? "Offline — " : "") + "Chat updates unavailable: " + error.message);
    throw error;
  }
}
function selectSession(sid, { replace = false, fromLocation = false } = {}) {
  const state = view;
  if (!state) return;
  state.modelDrawer?.close();
  if (sid === state.sid && state.initializedSelection) { closeChatList(Boolean(sid)); if (!sid) state.composer.focus(); return; }
  remember(draftKey(state.sid), state.composer.value);
  state.attachmentBySession.set(state.sid || "new", state.attachments);
  stashPending(state);
  state.sid = sid || null;
  state.initializedSelection = true;
  generation++;
  state.entries = [];
  state.offset = 0;
  // A session's tail waits for its history (which sets the offset); a new chat has nothing to wait for.
  state.historyReady = !sid;
  restorePending(state, sid);
  state.input = null;
  state.followups = new Map();
  state.droppedIds = new Set();
  state.stopping = false;
  state.tasks.clear();
  renderTasks();
  state.goalData = null;
  state.goalLastAt = 0;
  renderGoalBanner();
  state.chat = state.sessions.find((s) => s.session_id === sid) || (state.chat?.session_id === sid ? state.chat : null);
  state.composer.value = stored(draftKey(sid)) || "";
  state.attachments = state.attachmentBySession.get(sid || "new") || [];
  renderAttachments();
  if (!fromLocation) state.ctx.setParams({ s: sid || null, new: sid ? null : "1" }, { replace });
  state.live.hidden = true;
  state.earlier.hidden = true;
  state.settings?.close();
  state.turnFooter.textContent = "";
  state.turnFooter.hidden = true;
  state.lastPrompt = "";
  state.historyLoading?.cancel();
  state.historyLoading = null;
  setError(""); setBusy(Boolean(state.chat?.busy));
  const listWasOpen = state.sidebar.classList.contains("is-open");
  closeChatList(Boolean(sid && listWasOpen));
  showEmpty(); renderList(); updateHeader();
  if (sid) {
    state.historyLoading = V2.ui.skeleton(state.messages, 6, "text");
    loadHistory(sid);
    loadGoal(true);
  } else state.composer.focus();
  sizeComposer();
}
async function loadEarlier() {
  const state = view, token = generation;
  if (!state?.sid || !state.hasMore) return;
  const previousHeight = state.scroller.scrollHeight;
  const previousTop = state.scroller.scrollTop;
  state.earlier.disabled = true;
  try {
    const data = await V2.api.get(API + "history", { session_id: state.sid, limit: MAX_HISTORY, before: state.before });
    if (state !== view || token !== generation) return;
    state.entries = [...(data.messages || []), ...state.entries];
    state.before = data.start;
    state.hasMore = Boolean(data.has_more);
    state.earlier.hidden = !state.hasMore;
    renderMessages();
    state.scroller.scrollTop = previousTop + state.scroller.scrollHeight - previousHeight;
  } catch (error) { if (state === view) setError("Couldn't load earlier messages: " + error.message); }
  finally { if (state === view) state.earlier.disabled = false; }
}
function renderTurnFooter(result, error) {
  const state = view;
  if (!state) return;
  state.turnFooter.textContent = "";
  if (error) state.turnFooter.append(chatStatus("error", "Failed"), node("span", { text: String(error) }), node("button", {
    class: "btn sm", text: "Retry message", onClick: () => {
      if (!state.composer.value.trim()) state.composer.value = state.lastPrompt || stored(draftKey(state.sid)) || "";
      remember(draftKey(state.sid), state.composer.value);
      sizeComposer(); updateHeader(); state.composer.focus();
    },
  }));
  else if (result) {
    state.turnFooter.append(chatStatus("ok", "Done"));
    if (result.duration_ms != null) state.turnFooter.append(node("span", { text: V2.fmt.dur(result.duration_ms / 1000) }));
    if (result.num_turns != null) state.turnFooter.append(node("span", { text: result.num_turns + " turns" }));
  }
  state.turnFooter.hidden = !state.turnFooter.childElementCount;
}
function renderAttachments() {
  const state = view;
  if (!state) return;
  state.attachmentList.textContent = "";
  for (const attachment of state.attachments) {
    const chip = node("span", { class: "chat-attachment" });
    if (attachment.preview) chip.append(node("img", { src: attachment.preview, alt: "" }));
    chip.append(node("span", { class: "chat-attachment-name", title: attachment.name, text: attachment.name }),
      node("span", { class: "chat-attachment-size", text: fileSize(attachment.size) }));
    chip.append(node("button", { class: "btn ghost sm", type: "button", text: "Remove", "aria-label": "Remove " + attachment.name,
      onClick: () => { state.attachments = state.attachments.filter((item) => item !== attachment);
        state.attachmentBySession.set(state.sid || "new", state.attachments); renderAttachments(); } }));
    state.attachmentList.append(chip);
  }
  updateHeader();
}
async function attachFiles(files) {
  const state = view;
  if (!state || state.sending || state.readingFiles) return;
  const batch = Array.from(files || []);
  if (!batch.length) return;
  if (state.attachments.length + batch.length > MAX_ATTACHMENTS) {
    setError("A message can have at most 10 files."); return;
  }
  const total = state.attachments.reduce((sum, file) => sum + file.size, 0) + batch.reduce((sum, file) => sum + file.size, 0);
  const oversized = batch.find((file) => file.size > MAX_FILE_BYTES);
  if (oversized) { setError(oversized.name + " exceeds the 20 MB per-file limit."); return; }
  if (total > MAX_TOTAL_BYTES) { setError("Attachments exceed the 50 MB total limit."); return; }
  state.readingFiles = true;
  updateHeader();
  const selectedSession = state.sid || "new";
  try {
    const ready = [];
    for (const file of batch) {
      const dataUri = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(reader.error || new Error("Cannot read " + file.name));
        reader.readAsDataURL(file);
      });
      if (state !== view) return;
      const mime = file.type || "application/octet-stream";
      ready.push({ name: file.name || "clipboard-image.png", mime, size: file.size,
        data_base64: String(dataUri).split(",", 2)[1], preview: IMAGE_TYPES.has(mime) ? dataUri : null });
    }
    const existing = state.attachmentBySession.get(selectedSession) || [];
    state.attachmentBySession.set(selectedSession, existing.concat(ready));
    if ((state.sid || "new") === selectedSession) { state.attachments = state.attachmentBySession.get(selectedSession); renderAttachments(); setError(""); }
  } catch (error) { if (state === view) setError("Couldn't attach file: " + error.message); }
  finally { state.readingFiles = false; if (state === view) updateHeader(); }
}
function bubbleAttachments(row, blocks) {
  const list = node("div", { class: "chat-bubble-files" });
  for (const block of blocks) {
    const url = validUploadUrl(block.url) ? (V2.apiUrl ? V2.apiUrl(block.url) : block.url) :
      (block.type === "image" && IMAGE_TYPES.has(block.media_type) && block.data ? "data:" + block.media_type + ";base64," + block.data : "");
    if (block.type === "image" && url) {
      list.append(node("a", { href: url, target: "_blank", rel: "noopener noreferrer", "aria-label": "Open " + (block.name || "attached image") },
        node("img", { class: "chat-bubble-image", src: url, alt: block.name || "Attached image", loading: "lazy" })));
    } else if (block.type === "file") {
      const label = (block.name || "Attached file") + (block.size != null ? " · " + fileSize(block.size) : "");
      list.append(url ? node("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: label }) : node("span", { text: label }));
    }
  }
  if (list.childElementCount) row.append(list);
}
async function stopTurn() {
  const state = view;
  if (!state || !state.busy || !state.sid || state.stopping) return;
  const token = generation;
  state.stopping = true; updateHeader();
  try {
    const data = await V2.api.post(API + "stop", { session_id: state.sid });
    if (state === view && token === generation && Array.isArray(data?.dropped_ids)) {
      // Stop drops queued follow-up inputs; they never ran even if the old process is still exiting.
      for (const id of data.dropped_ids) state.droppedIds.add(id);
      applyFollowups(state);
      renderMessages();
    }
    await loadTail();
  }
  catch (error) { if (state === view) setError("Couldn't stop turn: " + error.message); }
  finally { if (state === view) { state.stopping = false; updateHeader(); } }
}
function trackQueued(state, item, data, sentGeneration) {
  item.queued = true;
  item.queuedId = data.queued_id || null;
  item.seq = null; item.pid = null;
  if (state !== view || sentGeneration !== generation || !item.queuedId) return;
  state.queuedItems.push(item);
  applyFollowups(state);  // the tail (or Stop) may already have reported this id
}
async function sendMessage(options = {}) {
  const state = view;
  if (!state || state.sending || state.stopping || state.readingFiles || state.effortSaving) return;
  const prompt = state.composer.value.trim();
  const sentAttachments = state.attachments.slice();
  if (!prompt && !sentAttachments.length) return;
  const sid = state.sid;
  const sentGeneration = generation;
  // Approach A: a steer interrupts the running turn by default (Steer click / Enter); Alt+Enter queues instead.
  const wantInterrupt = options?.interrupt !== false;
  const pendingItem = { prompt, attachments: sentAttachments, steer: Boolean(state.busy && sid),
    interrupt: wantInterrupt, interrupted: false, seq: null, pid: null,
    unconfirmed: false, queued: false, queuedId: null, awaiting: true };
  const serializedAttachments = sentAttachments.length
    ? sentAttachments.map(({ name, mime, data_base64 }) => ({ name, mime, data_base64 }))
    : undefined;
  let accepted = false;
  let steering = Boolean(state.busy && sid);
  state.sending = true;
  state.lastPrompt = prompt;
  state.pending.push(pendingItem);
  renderMessages();
  if (!steering) renderTurnFooter(null, null);
  updateHeader(); setError("");
  try {
    let data = null;
    if (steering) {
      try {
        const steerBody = { session_id: sid, prompt, interrupt: wantInterrupt };
        if (serializedAttachments) steerBody.attachments = serializedAttachments;
        data = await V2.api.post(API + "steer", steerBody);
        accepted = true;
        pendingItem.interrupted = Boolean(data?.interrupted);
        if (data?.queued) trackQueued(state, pendingItem, data, sentGeneration);
        else {
          pendingItem.seq = data?.input_seq ?? null;
          pendingItem.pid = data?.input_pid ?? null;
        }
        renderMessages();
      } catch (steerError) {
        if (steerError?.status === 409) {
          steering = false;
          pendingItem.steer = false;
          pendingItem.interrupt = false;
          if (state === view && sentGeneration === generation) setBusy(false);
        } else {
          throw steerError;
        }
      }
    }
    if (!steering) {
      const body = sid
        ? { session_id: sid, prompt, model: state.chat?.model || "", permission_mode: state.chat?.permission_mode || state.newMode }
        : { ...(state.newCwd ? { cwd: state.newCwd } : {}), prompt, model: state.newModel, effort: state.newEffort, permission_mode: state.newMode };
      if (serializedAttachments) body.attachments = serializedAttachments;
      data = await V2.api.post(API + "send", body);
      accepted = true;
      // The previous turn was finishing: the server keeps this message for the follow-up turn.
      if (data?.queued) { trackQueued(state, pendingItem, data, sentGeneration); renderMessages(); }
    }
    pendingItem.awaiting = false;
    if (state !== view) return;
    if (sentGeneration !== generation) {
      state.ctx.toast("Message accepted in another chat. Open it from the list.", { kind: "info" });
      loadSessions().catch(() => {});
      return;
    }
    recordConnection(true);
    // A queued input Stop already dropped had its draft handed back to the composer: leave that in place.
    if (!pendingItem.dropped) {
      if (state.composer.value.trim() === prompt) { remember(draftKey(sid), ""); state.composer.value = ""; sizeComposer(); }
      state.attachmentBySession.set(sid || "new", state.attachments.filter((a) => !sentAttachments.includes(a)));
      state.attachments = state.attachmentBySession.get(sid || "new");
      renderAttachments();
    }
    if (!sid && data?.session_id) {
      state.chat = { session_id: data.session_id, cli: data.cli, title: prompt.replace(/\s+/g, " ").slice(0, 60),
        cwd: state.newCwd, no_project: !state.newCwd, model: state.newModel, effort: state.newEffort, permission_mode: state.newMode };
      selectSession(data.session_id, { replace: true });
      state.attachmentBySession.delete("new");
      state.pending = [pendingItem];
      state.lastPrompt = prompt;
      renderMessages();
    }
    setBusy(true);
    await loadSessions();
    await loadTail();
  } catch (error) {
    pendingItem.awaiting = false;
    if (state === view && (sentGeneration === generation || accepted)) {
      if (!accepted) {
        state.pending = state.pending.filter((item) => item !== pendingItem);
        renderMessages();
        recordConnection(false, error);
      }
      setError(accepted ? "Message accepted, but updates failed: " + error.message + ". Refresh the transcript before retrying." :
        (steering ? "Couldn't steer: " : "Couldn't send message: ") + error.message + ". Your draft is still here.");
    }
  } finally { if (state === view) { state.sending = false; updateHeader(); } }
}
function openSwarm(sessionId, target) {
  if (!sessionId) return;
  const query = new URLSearchParams({ session: sessionId, agent: target || sessionId });
  if (target) query.set("target", target);
  location.hash = "#/swarm?" + query;
}
async function loadTasks() {
  const state = view, token = generation;
  if (!state?.sid) return;
  try {
    const data = await V2.api.get("/api/hierarchy");
    if (state !== view || token !== generation) return;
    const boss = (data.projects || []).flatMap((project) => project.bosses || []).find((item) => item.session_id === state.sid);
    const active = boss?.children || [];
    const now = Date.now();
    const activeIds = new Set(active.map((kid) => kid.id));
    for (const kid of active) state.tasks.set(kid.id, { child: kid, disappearedAt: null });
    for (const [id, task] of state.tasks) {
      if (!activeIds.has(id)) {
        if (!task.disappearedAt) task.disappearedAt = now;
        else if (now - task.disappearedAt > 60000) state.tasks.delete(id);
      }
    }
    renderTasks();
  } catch (error) { if (state === view && state.tasks.size) { state.taskStrip.hidden = false; state.taskError.textContent = "Tasks stale: " + error.message; } }
}
function renderTasks() {
  const state = view;
  if (!state) return;
  state.taskList.textContent = "";
  state.taskStrip.hidden = !state.tasks.size;
  state.taskError.textContent = "";
  state.taskToggle.textContent = "Tasks (" + state.tasks.size + ") " + (state.tasksCollapsed ? "Show" : "Hide");
  state.taskToggle.setAttribute("aria-expanded", String(!state.tasksCollapsed));
  state.taskList.hidden = state.tasksCollapsed;
  for (const task of state.tasks.values()) {
    const kid = task.child;
    const label = kid.label || kid.title || kid.role || kid.id;
    const kidId = kid.id == null ? "" : String(kid.id);
    const kidTitle = kid.title == null ? "" : String(kid.title);
    const full = kidId && kidTitle && kidTitle !== kidId && !kidId.includes("|") && !kidTitle.startsWith(kidId + ":")
      ? kidId + ": " + kidTitle : (kidTitle || label);
    const status = task.disappearedAt ? "Finished" : (kid.status || "Running");
    const button = node("button", { class: "chat-task", type: "button", onClick: () => openSwarm(state.sid, taskTarget(kid, state.sid)) },
      node("span", { class: "chat-task-title", title: full, "data-full-name": full, text: label }), chatStatus(task.disappearedAt ? "idle" : "running", status));
    const last = kid.kind === "subagent" ? kid.events?.[0] : kid.live_log?.at(-1);
    if (last) button.append(node("span", { class: "chat-task-detail", text: typeof last === "string" ? last :
      [last.tool_name || last.event_type, last.tool_input].filter(Boolean).join(" · ") }));
    state.taskList.append(button);
  }
}
async function saveSetting(key, value, control, { state, sessionId, token, feedback }) {
  feedback.textContent = "Saving…";
  const previous = sessionId ? state.chat?.[key] : (key === "model" ? state.newModel : state.newMode);
  try {
    if (sessionId) await V2.api.post(API + "settings", { session_id: sessionId, [key]: value });
    if (state !== view || token !== generation) return false;
    if (sessionId) {
      if (state.chat?.session_id === sessionId) state.chat[key] = value;
    } else if (key === "model") {
      state.newModel = value;
      remember(LAST_MODEL, value);
    } else {
      state.newMode = value;
      remember(LAST_MODE, value);
    }
    feedback.textContent = sessionId ? "Saved for this chat" : "Saved for new chats";
    updateHeader();
    return true;
  } catch (error) {
    if (state === view && token === generation) {
      control.value = previous || "";
      feedback.textContent = "Not saved: " + error.message;
    }
    return false;
  }
}
function showSettings() {
  const state = view;
  if (!state) return;
  state.settings?.close();
  state.connectionDrawer?.close();
  state.modelDrawer?.close();
  const active = state.chat;
  const content = node("div", { class: "chat-settings" });
  const feedback = node("p", { class: "chat-settings-feedback", role: "status" });
  const saveContext = { state, sessionId: state.sid, token: generation, feedback };
  if (!active && !state.sid) {
    const cwd = state.newCwd;
    const currentCwd = node("p", { class: "chat-selected-path mono", text: cwd ? shortPath(cwd, state.overview.home) : "No project" });
    const projectFilter = node("input", { type: "search", placeholder: "Filter projects or enter /path", "aria-label": "Filter projects or enter a full path", autocomplete: "off" });
    const projectList = node("div", { class: "chat-picker-list", "aria-label": "Projects" });
    const projectSection = node("section", {}, node("h3", { text: "Working directory" }), currentCwd, projectFilter, projectList);
    content.append(projectSection);
    function chooseProject(path) {
      state.newCwd = path;
      remember(LAST_CWD, path || "__none__");
      currentCwd.textContent = path ? shortPath(path, state.overview.home) : "No project";
      updateHeader();
      renderProjects();
    }
    function renderProjects() {
      const q = projectFilter.value.trim().toLowerCase();
      const matches = (state.overview.projects || []).filter((p) => (p.name + " " + p.path).toLowerCase().includes(q));
      projectList.textContent = "";
      if (!q) projectList.append(node("button", { class: "chat-picker-option", text: "No project", onClick: () => chooseProject("") }));
      for (const item of matches) projectList.append(node("button", { class: "chat-picker-option", text: item.name + " · " + shortPath(item.path, state.overview.home), onClick: () => chooseProject(item.path) }));
      if (q.startsWith("/") || q.startsWith("~/")) {
        const expanded = q.startsWith("~/") ? state.overview.home + q.slice(1) : projectFilter.value.trim();
        projectList.append(node("button", { class: "chat-picker-option mono", text: "Use " + expanded, onClick: () => chooseProject(expanded) }));
      }
      if (!projectList.childElementCount) projectList.append(node("p", { class: "secondary", text: "No matching project. Enter an absolute path to use another directory." }));
    }
    projectFilter.addEventListener("input", renderProjects);
    projectFilter.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && projectFilter.value) { event.stopImmediatePropagation(); projectFilter.value = ""; renderProjects(); }
      if (event.key === "Enter") { event.preventDefault(); projectList.querySelector("button")?.click(); }
    });
    renderProjects();
  }

  const mode = node("select", { "aria-label": "Permission mode" });
  for (const value of state.overview.permission_modes || [DEFAULT_MODE]) mode.append(node("option", { value, text: value }));
  mode.value = active?.permission_mode || state.newMode;
  mode.addEventListener("change", () => saveSetting("permission_mode", mode.value, mode, saveContext));
  content.append(node("section", {}, node("h3", { text: "Permission mode" }), mode));
  state.settingsEffort = effortSelect();
  content.append(node("section", {}, node("h3", { text: "Effort" }), state.settingsEffort));
  updateHeader();

  if (active?.session_id) {
    const id = node("input", { class: "mono", type: "text", readonly: "", value: active.session_id, "aria-label": "Session ID" });
    content.append(node("section", {}, node("h3", { text: "Session ID" }), node("div", { class: "chat-settings-row" }, id, node("button", {
      class: "btn", text: "Copy", onClick: () => copyText(active.session_id, id).then(() => { feedback.textContent = "Session ID copied"; }).catch((err) => { feedback.textContent = err.message; }),
    }))));
    content.append(node("button", { class: "btn danger", text: "Delete this chat", onClick: () => { state.settings?.close(); deleteChat(active); } }));
  }
  if (state.overview.boss_mode) content.append(node("p", { class: "secondary", text: "Boss mode dispatches work to the swarm; subagents are allowed." }));
  content.append(feedback);
  state.settings = V2.ui.drawer({ title: "Chat settings", content, onClose: () => { if (state.settings) state.settings = null; } });
}
function showModelPicker() {
  const state = view;
  if (!state) return;
  state.settings?.close();
  state.connectionDrawer?.close();
  state.modelDrawer?.close();
  const sessionId = state.sid;
  const content = node("div", { class: "chat-settings" });
  const feedback = node("p", { class: "chat-settings-feedback", role: "status" });
  const saveContext = { state, sessionId, token: generation, feedback };
  const model = node("select", { "aria-label": "Model" });
  const modelSearch = node("input", { type: "search", placeholder: "Filter models or enter custom ID", "aria-label": "Filter models" });
  const modelList = node("div", { class: "chat-picker-list", "aria-label": "Models" });
  const modelMeta = node("p", { class: "secondary" });
  let provider = stored("santa.v2.chat.provider") || "";
  let recent;
  try { recent = JSON.parse(stored("santa.v2.chat.recentModels") || "[]").filter((id) => typeof id === "string").slice(0, 6); }
  catch { recent = []; }
  const providers = node("div", { class: "chat-model-providers", "aria-label": "Model providers" });
  const modelSection = node("section", {}, node("div", { class: "chat-settings-row" }, node("button", {
    class: "btn ghost sm", text: "Refresh", onClick: () => loadModels(true),
  })), model, modelSearch, providers, modelList, modelMeta);
  content.append(modelSection);
  function renderModels() {
    const models = state.models.models || [];
    const chosen = sessionId ? (state.chat?.model || "") : state.newModel;
    model.textContent = "";
    model.append(node("option", { value: "", text: "Default — CLI settings" }));
    if (chosen && !models.some((m) => m.id === chosen)) model.append(node("option", { value: chosen, text: chosen + " (custom)" }));
    for (const item of models) model.append(node("option", { value: item.id, text: item.id }));
    model.value = chosen;
    providers.textContent = "";
    const counts = new Map();
    for (const item of models) { const p = item.id.includes("/") ? item.id.split("/")[0] : "other"; counts.set(p, (counts.get(p) || 0) + 1); }
    for (const [id, label] of [["", "All"], ...(recent.length ? [["recent", "Recent"]] : []), ...Array.from(counts.keys()).map((p) => [p, p])]) {
      const count = id === "recent" ? recent.length : (counts.get(id) || (id ? 0 : models.length));
      const button = node("button", { class: "btn ghost sm" + (provider === id ? " is-selected" : ""), text: label + " " + count,
        onClick: () => { provider = id; remember("santa.v2.chat.provider", id); renderModels(); } });
      button.setAttribute("aria-pressed", String(provider === id)); providers.append(button);
    }
    modelList.textContent = "";
    const tokens = modelSearch.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const source = provider === "recent" ? recent.map((id) => models.find((m) => m.id === id) || { id }) : models;
    const found = source.filter((m) => (!provider || provider === "recent" || m.id.startsWith(provider + "/")) &&
      tokens.every((t) => m.id.toLowerCase().includes(t))).sort((a, b) => {
        if (!tokens.length || provider === "recent") return 0;
        const score = (id) => tokens.reduce((n, token) => n + (id.split("/").at(-1).toLowerCase().startsWith(token) ? -1000 : id.toLowerCase().indexOf(token)), 0);
        return score(a.id) - score(b.id) || a.id.localeCompare(b.id);
      });
    if (!tokens.length && !provider) modelList.append(node("button", { class: "chat-picker-option", text: "Default — CLI settings", onClick: () => chooseModel("") }));
    for (const item of found) modelList.append(node("button", { class: "chat-picker-option mono", text: item.id, onClick: () => chooseModel(item.id) }));
    const custom = modelSearch.value.trim();
    if (custom && !/\s/.test(custom) && !found.some((m) => m.id === custom)) modelList.append(node("button", {
      class: "chat-picker-option mono", text: "Use custom ID " + custom, onClick: () => chooseModel(custom),
    }));
    if (!modelList.childElementCount) modelList.append(node("p", { class: "secondary", text: state.models.error || "No matching models" }));
    modelMeta.textContent = state.models.error ? "Model list unavailable: " + state.models.error : models.length + " chat models" +
      (state.models.fetchedAt ? " · updated " + V2.fmt.rel(state.models.fetchedAt) : "");
  }
  function chooseModel(id) {
    modelSearch.value = "";
    model.value = id;
    saveSetting("model", id, model, saveContext).then((saved) => {
      if (saved && id) {
        recent = [id, ...recent.filter((item) => item !== id)].slice(0, 6);
        remember("santa.v2.chat.recentModels", JSON.stringify(recent));
      }
      renderModels();
    });
  }
  model.addEventListener("change", () => chooseModel(model.value));
  modelSearch.addEventListener("input", renderModels);
  modelSearch.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && modelSearch.value) { event.stopImmediatePropagation(); modelSearch.value = ""; renderModels(); }
    if (event.key === "Enter") { event.preventDefault(); modelList.querySelector("button")?.click(); }
  });
  async function loadModels(force) {
    modelMeta.textContent = "Loading chat models…";
    try {
      const data = await V2.api.get(API + "models", force ? { refresh: 1 } : null);
      if (state !== view) return;
      state.models = { models: data.models || [], fetchedAt: data.fetched_at || 0, error: data.error || "" };
    } catch (error) { if (state === view) state.models.error = error.message; }
    renderModels();
  }
  content.append(feedback);
  renderModels();
  state.modelDrawer = V2.ui.drawer({ title: "Model", content, onClose: () => { state.modelDrawer = null; } });
  model.focus({ preventScroll: true });
  loadModels(false);
}
async function deleteChat(chat) {
  const state = view;
  if (!state || !chat?.session_id) return;
  const accepted = await state.ctx.confirm({ title: "Delete chat?", body: "Remove “" + labelFor(chat) + "” from the chat list. The session transcript file remains on disk." +
    (chat.busy ? " Its running turn will be stopped first." : ""), confirmLabel: "Delete chat", cancelLabel: "Keep chat", danger: true });
  if (!accepted || state !== view) return;
  try {
    if (chat.busy) {
      await V2.api.post(API + "stop", { session_id: chat.session_id });
      let idle = false;
      for (let attempts = 0; attempts < 20; attempts++) {
        const tail = await V2.api.get(API + "tail", { session_id: chat.session_id, offset: 0 });
        if (!tail.busy) { idle = true; break; }
        await new Promise((resolve) => setTimeout(resolve, 400));
      }
      if (!idle) throw new Error("The running turn has not stopped; try again after it finishes.");
    }
    await V2.api.post(API + "delete", { session_id: chat.session_id });
    if (state !== view) return;
    if (state.sid === chat.session_id) selectSession(null);
    pendingBySession.delete(chat.session_id);
    state.sessions = state.sessions.filter((s) => s.session_id !== chat.session_id);
    renderList(); state.ctx.toast("Chat removed", { kind: "ok" });
    loadSessions();
  } catch (error) { if (state === view) setError("Couldn't delete chat: " + error.message); }
}
function renameChat(chat) {
  const state = view;
  if (!state || !chat) return;
  const form = node("form", { class: "chat-rename" });
  const input = node("input", { type: "text", value: chat.title || "", maxlength: "160", "aria-label": "New chat title", required: "" });
  const feedback = node("p", { class: "chat-settings-feedback", role: "alert" });
  form.append(node("label", {}, node("span", { text: "Title" }), input), feedback, node("button", { class: "btn primary", type: "submit", text: "Save title" }));
  const drawer = V2.ui.drawer({ title: "Rename chat", content: form });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const title = input.value.trim();
    if (!title) { feedback.textContent = "Enter a title."; return; }
    const button = form.querySelector('button[type="submit"]'); button.disabled = true;
    try {
      await V2.api.post(API + "rename", { session_id: chat.session_id, title });
      chat.title = title;
      if (state === view) { if (state.sid === chat.session_id) state.chat.title = title; renderList(); updateHeader(); state.ctx.toast("Title saved", { kind: "ok" }); }
      drawer.close();
    } catch (error) { feedback.textContent = "Couldn't rename chat: " + error.message; button.disabled = false; }
  });
  input.focus(); input.select();
}
function applyFullscreen() {
  if (!view) return;
  const full = view.ctx.params.full === "1";
  document.documentElement.classList.toggle("chat-fullscreen", full);
  view.fullscreen.textContent = full ? "Exit full screen" : "Full screen";
  view.fullscreen.setAttribute("aria-pressed", String(full));
}
function onLocation() {
  if (!view || !location.hash.startsWith("#/chat")) return;
  const query = location.hash.split("?")[1] || "";
  const params = new URLSearchParams(query);
  view.ctx.params = Object.fromEntries(params);
  applyFullscreen();
  const sid = params.get("s") || null;
  if (sid !== view.sid) selectSession(sid, { fromLocation: true });
}
function mobileChat() { return matchMedia("(max-width: 899px), (pointer: coarse) and (max-width: 1100px)").matches; }
function closeChatList(focus = false) {
  if (!view) return;
  view.sidebar.classList.remove("is-open");
  view.sidebar.removeAttribute("role");
  view.sidebar.removeAttribute("aria-modal");
  view.thread.inert = false;
  for (const element of view.sheetBackground || []) element.inert = false;
  view.listToggle.setAttribute("aria-expanded", String(!mobileChat() && !view.sidebar.classList.contains("is-collapsed")));
  if (focus) view.listToggle.focus({ preventScroll: true });
}
function sizeComposer() {
  if (!view) return;
  view.composer.style.height = "auto";
  view.composer.style.height = Math.max(44, Math.min(view.composer.scrollHeight + 2, 140)) + "px";
}
function updateViewport() {
  if (!view) return;
  const viewport = window.visualViewport;
  const root = document.documentElement;
  // The SantaWork desktop WebView implements page zoom as CSS zoom on <html>; a root zoom scales every px length
  // (and the 100dvh fallback), so pinned values are written pre-divided to land on the real window.
  const zoom = Number(root.style.zoom) || parseFloat(globalThis.getComputedStyle?.(root)?.zoom) || 1;
  // Pinch/browser zoom stays browser-owned: stop following the visual viewport, but keep the custom
  // properties pinned to the unzoomed layout viewport because the 100dvh fallback is itself scaled.
  if (viewport && Math.abs(viewport.scale - 1) > 0.01) {
    root.style.setProperty("--chat-viewport-height", (window.innerHeight / zoom) + "px");
    root.style.setProperty("--chat-viewport-top", "0px");
    root.classList.toggle("chat-compact", window.innerHeight <= 500);
  } else {
    if (viewport) {
      root.style.setProperty("--chat-viewport-height", (viewport.height / zoom) + "px");
      root.style.setProperty("--chat-viewport-top", (viewport.offsetTop / zoom) + "px");
    }
    root.classList.toggle("chat-compact", (viewport?.height || window.innerHeight) <= 500);
  }
  if (!mobileChat()) closeChatList();
  // window.innerWidth does not change under a root zoom; the unzoomed clientWidth does.
  if (view.viewportWidth !== root.clientWidth) {
    view.viewportWidth = root.clientWidth;
    sizeComposer();
  }
}
function goalStatusTone(st) {
  if (st === "done") return "ok";
  if (st === "blocked") return "error";
  if (st === "paused") return "warn";
  if (st === "active") return "running";
  return "idle";
}
function goalMilestoneGlyph(m, unblocked) {
  if (m.status === "done" || m.status === "verified") return "✓";
  if (m.status === "in_progress") return "▶";
  if (m.status === "blocked") return "⛔";
  if (m.status === "skipped") return "–";
  return unblocked.has(m.id) ? "○" : "⏳";
}
async function loadGoal(force) {
  const state = view;
  if (!state || !state.sid) {
    if (state) { state.goalData = null; renderGoalBanner(); }
    return;
  }
  const now = Date.now();
  if (!force && now - state.goalLastAt < GOAL_POLL_MS) return;
  state.goalLastAt = now;
  const seq = ++state.goalFetchSeq;
  const sid = state.sid;
  const cwd = state.chat?.cwd || "";
  try {
    const res = await V2.api.get(GOALS_API + "for-session", { session_id: sid, cwd });
    if (state !== view || seq !== state.goalFetchSeq || state.sid !== sid) return;
    state.goalData = res && res.goal ? res.goal : null;
    renderGoalBanner();
  } catch {
    // Goals are optional; never break chat polling when absent or mocked.
  }
}
async function runGoalAction(goalId, path, payload, toastMsg) {
  const state = view;
  if (!state) return;
  try {
    const res = await V2.api.post(GOALS_API + path, payload);
    if (state !== view) return;
    if (res && res.goal) {
      state.goalData = res.goal;
      renderGoalBanner();
    } else {
      loadGoal(true);
    }
    if (toastMsg && V2.ui?.toast) V2.ui.toast(toastMsg);
  } catch (err) {
    setError("Goal action failed: " + (err?.message || String(err)));
  }
}
function renderGoalBanner() {
  const state = view;
  if (!state || !state.goalBanner) return;
  const goal = state.goalData;
  const box = state.goalBanner;
  box.textContent = "";
  if (!goal) { box.hidden = true; return; }
  box.hidden = false;
  const prog = goal.progress || { percent: 0, completed: 0, total: 0, unblocked_ids: [] };
  const pct = Math.max(0, Math.min(100, Number(prog.percent) || 0));
  const fill = node("span", { class: "chat-goal-fill" });
  fill.style.width = pct + "%";
  const bar = node("div", {
    class: "chat-goal-bar",
    role: "progressbar",
    "aria-valuenow": String(pct),
    "aria-valuemin": "0",
    "aria-valuemax": "100",
    "aria-label": "Project goal completion",
  }, fill);
  const autoText = goal.status === "blocked"
    ? ("Blocked" + (goal.blocked_reason ? ": " + goal.blocked_reason : ""))
    : goal.status === "paused"
      ? "Auto paused"
      : goal.auto_continue
        ? ("Auto · " + (goal.nudges_sent || 0) + "/" + (goal.max_nudges || 5))
        : "Manual";
  const actions = [];
  if (goal.status === "active" || goal.status === "blocked" || goal.status === "paused") {
    if (goal.owner_chat_sid) {
      actions.push(node("button", {
        class: "btn sm",
        type: "button",
        text: "Wake Boss",
        onClick: () => runGoalAction(goal.id, "nudge", { goal_id: goal.id }, "Woke Boss for goal continuation"),
      }));
    }
    if (goal.status === "active") {
      actions.push(node("button", {
        class: "btn sm ghost",
        type: "button",
        text: "Pause",
        onClick: () => runGoalAction(goal.id, "status", { goal_id: goal.id, action: "pause" }, "Paused goal auto-continue"),
      }));
    } else {
      actions.push(node("button", {
        class: "btn sm ghost",
        type: "button",
        text: "Resume",
        onClick: () => runGoalAction(goal.id, "status", { goal_id: goal.id, action: "resume" }, "Resumed goal auto-continue"),
      }));
    }
  }
  actions.push(node("button", {
    class: "btn sm ghost",
    type: "button",
    "aria-expanded": String(state.goalExpanded),
    text: state.goalExpanded ? "Hide milestones" : "Milestones",
    onClick: () => { state.goalExpanded = !state.goalExpanded; renderGoalBanner(); },
  }));
  const head = node("div", { class: "chat-goal-head" },
    node("div", { class: "chat-goal-meta" },
      chatStatus(goalStatusTone(goal.status), String(goal.status || "active")),
      node("strong", { class: "chat-goal-title", text: goal.title || goal.id, title: goal.title || goal.id }),
      node("span", { class: "chat-goal-pct num", text: pct + "% (" + (prog.completed || 0) + "/" + (prog.total || 0) + ")" }),
      node("span", { class: "chat-goal-auto", text: autoText, title: autoText }),
    ),
    node("div", { class: "chat-goal-actions" }, ...actions),
  );
  box.append(head, bar);
  if (state.goalExpanded && Array.isArray(goal.milestones) && goal.milestones.length) {
    const unblocked = new Set(prog.unblocked_ids || []);
    const listEl = node("ul", { class: "chat-goal-milestones" });
    for (const m of goal.milestones) {
      const deps = Array.isArray(m.depends_on) && m.depends_on.length ? (" ← " + m.depends_on.join(", ")) : "";
      const pipes = Array.isArray(m.pipeline_ids) && m.pipeline_ids.length ? (" · " + m.pipeline_ids.join(", ")) : "";
      const detail = m.blocked_reason ? (" — " + m.blocked_reason) : (m.evidence ? (" — " + m.evidence) : "");
      listEl.append(node("li", { class: "chat-goal-ms is-" + String(m.status || "pending") },
        node("span", { class: "chat-goal-glyph", "aria-hidden": "true", text: goalMilestoneGlyph(m, unblocked) }),
        node("span", { class: "chat-goal-ms-id mono", text: m.id }),
        node("span", { class: "chat-goal-ms-title", text: (m.title || "") + deps + pipes, title: (m.title || "") + detail }),
        node("span", { class: "chat-goal-ms-state", text: m.status || "pending" }),
      ));
    }
    box.append(listEl);
  }
}
function mount(host, ctx) {
  host.classList.add("t-chat");
  document.documentElement.classList.add("chat-workspace");
  const sidebar = node("aside", { class: "chat-sidebar", "aria-label": "Chat sessions" });
  const list = node("div", { class: "chat-session-list" });
  const projectChips = node("div", { class: "chat-project-chips", "aria-label": "Filter by project" });
  const search = node("input", { type: "search", placeholder: "Search chats", "aria-label": "Search chats" });
  const busControls = node("div", { class: "agents-ui chat-agent-filters" }); busControls.hidden = true;
  const nav = node("a", { class: "btn ghost chat-nav", href: "#/overview", text: "Overview", "aria-label": "Back to dashboard overview" });
  const listToggle = node("button", { class: "btn primary chat-list-toggle", text: "Chats", "aria-expanded": "false", "aria-controls": "chat-sessions" });
  sidebar.id = "chat-sessions";
  sidebar.append(node("div", { class: "chat-sidebar-head" }, node("strong", { text: "Conversations" }), node("button", {
    class: "btn primary", text: "New chat", onClick: () => selectSession(null),
  }), node("button", { class: "btn ghost chat-sidebar-close", type: "button", text: "Close", "aria-label": "Close chat list",
    onClick: () => closeChatList(true) })), projectChips, busControls, search, list);
  const title = node("strong", { class: "chat-title", text: "New chat" });
  const settings = node("button", { class: "btn ghost chat-settings-button", type: "button", text: "Settings", onClick: showSettings });
  const modelSettings = node("button", { class: "btn ghost chat-model-settings-button", type: "button", text: "Model", onClick: showModelPicker });
  const thinking = node("button", { class: "btn ghost chat-thinking", type: "button", text: "Thinking", "aria-pressed": "false" });
  const fullscreen = node("button", { class: "btn ghost chat-fullscreen", type: "button", text: "Full screen" });
  const project = node("span", { class: "chat-project", text: "No project" });
  const status = node("span", { class: "chat-status" });
  const connection = node("button", { class: "btn ghost chat-connection", type: "button", "aria-label": "Chat connection details", onClick: showConnectionDetails });
  const messages = node("div", { class: "chat-messages", "aria-live": "polite" });
  const earlier = node("button", { class: "btn ghost chat-earlier", text: "Load earlier messages", onClick: loadEarlier });
  earlier.hidden = true;
  const live = node("div", { class: "chat-live", role: "status" }); live.hidden = true;
  const turnFooter = node("div", { class: "chat-turn-footer", role: "status" }); turnFooter.hidden = true;
  const latest = node("button", { class: "btn chat-latest", text: "Jump to latest", onClick: () => { scroller.scrollTop = scroller.scrollHeight; } }); latest.hidden = true;
  const scroller = node("div", { class: "chat-scroller", tabindex: "0", "aria-label": "Chat transcript" }, earlier, messages, live, turnFooter);
  const transcript = node("div", { class: "chat-transcript" }, scroller, latest);
  const error = node("div", { class: "chat-error", role: "alert" }); error.hidden = true;
  const composer = node("textarea", { rows: "1", placeholder: "Message Boss…", "aria-label": "Message Boss" });
  composer.value = stored(draftKey(null)) || "";
  const attachmentInput = node("input", { type: "file", multiple: "", "aria-label": "Choose files" }); attachmentInput.hidden = true;
  const attach = node("button", { class: "btn", type: "button", text: "Attach", onClick: () => attachmentInput.click() });
  const attachmentList = node("div", { class: "chat-attachment-list", "aria-live": "polite" });
  const send = node("button", { class: "btn primary", type: "button", text: "Send", onClick: () => sendMessage() });
  const stop = node("button", { class: "btn danger chat-stop", type: "button", text: "Stop", onClick: stopTurn });
  stop.hidden = true;
  const effort = effortSelect();
  effort.id = "composer-effort";
  const modelName = node("span", { class: "chat-model-name", text: "Default" });
  const modelButton = node("button", { class: "btn ghost chat-model-button", type: "button", "aria-haspopup": "dialog", onClick: showModelPicker },
    node("span", { class: "chat-model-label", text: "Model" }), modelName);
  const form = node("div", { class: "chat-composer" }, error, attachmentList, attachmentInput,
    node("div", { class: "chat-compose-options" }, modelButton, node("label", { class: "chat-effort-label" }, node("span", { text: "Effort" }), effort)),
    node("div", { class: "chat-compose-row" }, attach, composer, send, stop),
    node("p", { class: "chat-hint", text: "Enter to send / interrupt · Alt+Enter to queue · Shift+Enter for a new line" }));
  const taskToggle = node("button", { class: "btn ghost", type: "button", "aria-expanded": "true", "aria-controls": "chat-tasks", text: "Tasks" });
  const taskList = node("div", { class: "chat-task-list", id: "chat-tasks" });
  const taskError = node("p", { class: "chat-task-error", role: "status" });
  const taskStrip = node("section", { class: "chat-tasks", "aria-label": "Session tasks" }, taskToggle, taskList, taskError); taskStrip.hidden = true;
  const more = node("button", { class: "btn ghost chat-more", type: "button", text: "More", "aria-label": "More chat actions" });
  more.addEventListener("click", () => { if (view?.host !== host) return; view.moreMenu = V2.ui.menu(more, [
    { label: "Thinking", checked: view.expandThinking, onSelect: () => thinking.click() },
    { label: view.ctx.params.full === "1" ? "Exit full screen" : "Full screen", onSelect: () => fullscreen.click() },
    { label: "Settings", onSelect: showSettings },
    { label: "Model", onSelect: showModelPicker },
    { label: "Connection", onSelect: showConnectionDetails },
  ]); });
  const goalBanner = node("section", { class: "chat-goal-banner", "aria-label": "Project Goal Progress" });
  goalBanner.hidden = true;
  const thread = node("section", { class: "chat-thread", "aria-label": "Conversation" },
    node("header", { class: "chat-thread-head" },
      node("div", { class: "chat-thread-main" }, nav, listToggle, node("div", { class: "chat-thread-identity" }, title, project)),
      node("div", { class: "chat-thread-controls" }, status, connection,
        node("div", { class: "chat-thread-actions" }, thinking, fullscreen, settings, modelSettings, more))),
    goalBanner, transcript, taskStrip, form);
  host.append(sidebar, thread);
  view = { ctx, host, sidebar, list, busControls, directory: null, busHost: null, projectChips, projectFilter: stored("santa.v2.chat.project") || "all", search, listToggle, title, project, status, connection, messages, earlier,
    goalBanner, goalData: null, goalExpanded: false, goalFetchSeq: 0, goalLastAt: 0,
    live, turnFooter, latest, scroller, error, composer, send, stop, settings: null, modelDrawer: null, connectionDrawer: null, fullscreen, thinking, expandThinking: stored("santa.v2.chat.expandThinking") === "true", attachmentInput, attachmentList,
    attachmentBySession: new Map(), attachments: [], readingFiles: false, sessions: [], entries: [], offset: 0, historyReady: false, historyFetch: null, tailRun: null, directorySig: null, timeNodes: [], sid: null, chat: null, pending: [], input: null,
    queuedItems: [], followups: new Map(), droppedIds: new Set(),
    busy: false, sending: false, stopping: false, effort, modelButton, modelName, thread, effortSaving: false, newEffort: EFFORTS.includes(stored(LAST_EFFORT)) ? stored(LAST_EFFORT) : "",
    initialized: false, initializedSelection: false, startedAt: 0,
    latency: null, samples: [], failures: 0, lastGood: 0,
    taskToggle, taskList, taskError, taskStrip, tasks: new Map(), tasksCollapsed: false,
    overview: { home: "", projects: [], permission_modes: [DEFAULT_MODE], default_permission_mode: DEFAULT_MODE, boss_mode: false },
    models: { models: [], fetchedAt: 0, error: "" }, newCwd: stored(LAST_CWD) === "__none__" ? "" : (stored(LAST_CWD) || ""),
    newModel: stored(LAST_MODEL) || "", newMode: stored(LAST_MODE) || DEFAULT_MODE };
  view.listLoading = V2.ui.skeleton(list, 5, "text");
  // A root zoom change resizes <html> but fires no window resize, so the shell recomputes from here.
  // Embeddings without ResizeObserver (e.g. the Node test shim) still work: window resize covers them.
  view.rootObserver = typeof ResizeObserver === "function" ? new ResizeObserver(() => { if (view?.host === host) updateViewport(); }) : null;
  view.rootObserver?.observe(document.documentElement);
  showEmpty(); updateHeader(); showConnection(); applyFullscreen(); updateViewport();
  window.addEventListener("resize", updateViewport);
  window.visualViewport?.addEventListener("resize", updateViewport);
  window.visualViewport?.addEventListener("scroll", updateViewport);
  listToggle.setAttribute("aria-expanded", String(!mobileChat()));
  thinking.setAttribute("aria-pressed", String(view.expandThinking));
  thinking.addEventListener("click", () => {
    view.expandThinking = !view.expandThinking;
    remember("santa.v2.chat.expandThinking", String(view.expandThinking));
    thinking.setAttribute("aria-pressed", String(view.expandThinking));
    host.querySelectorAll(".chat-thinking-block").forEach((detail) => { detail.open = view.expandThinking; });
  });
  fullscreen.addEventListener("click", () => { ctx.setParams({ full: ctx.params.full === "1" ? null : "1" }); applyFullscreen(); });
  search.value = ctx.params.q || "";
  search.addEventListener("input", renderList);
  const onPageSearch = (event) => { if (event.target.id === "page-search") { search.value = event.target.value; renderList(); } };
  document.addEventListener("input", onPageSearch);
  view.onPageSearch = onPageSearch;
  taskToggle.addEventListener("click", () => { view.tasksCollapsed = !view.tasksCollapsed; renderTasks(); });
  listToggle.addEventListener("click", () => {
    const mobile = mobileChat();
    const open = mobile ? sidebar.classList.toggle("is-open") : sidebar.classList.toggle("is-collapsed");
    thread.inert = mobile && open;
    if (mobile && open) {
      sidebar.setAttribute("role", "dialog"); sidebar.setAttribute("aria-modal", "true");
      view.sheetBackground = document.querySelectorAll(".topbar, .shell > .sidebar");
      for (const element of view.sheetBackground) element.inert = true;
    } else closeChatList();
    listToggle.setAttribute("aria-expanded", String(mobile ? open : !open));
    if (mobile && open) sidebar.querySelector("button").focus({ preventScroll: true });
    else if (document.activeElement === search) listToggle.focus();
  });
  attachmentInput.addEventListener("change", () => { const files = Array.from(attachmentInput.files || []); attachmentInput.value = ""; attachFiles(files); });
  form.addEventListener("paste", (event) => {
    const images = Array.from(event.clipboardData?.files || []).filter((file) => IMAGE_TYPES.has(file.type));
    if (images.length) { event.preventDefault(); attachFiles(images); }
  });
  form.addEventListener("dragover", (event) => { if (event.dataTransfer?.types?.includes("Files")) { event.preventDefault(); form.classList.add("is-dragging"); } });
  form.addEventListener("dragleave", (event) => { if (!form.contains(event.relatedTarget)) form.classList.remove("is-dragging"); });
  form.addEventListener("drop", (event) => { event.preventDefault(); form.classList.remove("is-dragging"); attachFiles(event.dataTransfer?.files); });
  composer.addEventListener("input", () => { remember(draftKey(view.sid), composer.value); sizeComposer(); updateHeader(); });
  composer.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    if (event.altKey) {
      // Alt+Enter (Option+Enter): soft steer — hand the input over without interrupting the running turn.
      if (!(view?.busy && (composer.value.trim() || view.attachments.length))) return;
      event.preventDefault();
      sendMessage({ interrupt: false });
      return;
    }
    if (!matchMedia("(min-width: 900px) and (pointer: fine)").matches) return;
    event.preventDefault();
    if (view?.busy && !composer.value.trim() && !view.attachments.length) return;
    sendMessage();
  });
  scroller.addEventListener("scroll", () => {
    latest.hidden = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 96;
  });
  window.addEventListener("popstate", onLocation);
  window.addEventListener("hashchange", onLocation);
  V2.api.get(API + "overview").then((data) => {
    if (view?.host === host) { view.overview = data; if (!(data.permission_modes || []).includes(view.newMode)) view.newMode = data.default_permission_mode || DEFAULT_MODE; }
  }).catch((error) => { if (view?.host === host) setError("Couldn't load chat settings: " + error.message); });
  const onEscape = (event) => {
    if (!sidebar.classList.contains("is-open")) return;
    if (event.key === "Escape") { event.preventDefault(); closeChatList(true); }
    if (event.key === "Tab") {
      const controls = sidebar.querySelectorAll('button:not([disabled]), a[href], input, select, summary');
      const first = controls[0], last = controls[controls.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
  };
  host.addEventListener("keydown", onEscape);
  const onNetwork = () => { showConnection(); if (navigator.onLine) ping().catch(() => {}); };
  window.addEventListener("online", onNetwork);
  window.addEventListener("offline", onNetwork);
  view.onNetwork = onNetwork;
  view.elapsedTimer = setInterval(() => { if (view?.host === host && view.busy && !document.hidden) updateHeader(); }, 1000);
  ctx.poll(loadSessions, 10000);
  ctx.poll(loadTail, 2500);
  ctx.poll(loadTasks, 5000);
  ctx.poll(ping, 5000);
}
V2.register({ id: "chat", title: "Chat", group: "Work", keys: "c", purpose: "Read and continue Boss conversations.", mount,
  unmount() {
    const state = view;
    closeChatList();
    generation++;
    document.documentElement.classList.remove("chat-fullscreen");
    document.documentElement.classList.remove("chat-workspace", "chat-compact");
    if (window.visualViewport) {
      document.documentElement.style.removeProperty("--chat-viewport-height");
      document.documentElement.style.removeProperty("--chat-viewport-top");
    }
    window.removeEventListener("resize", updateViewport);
    window.visualViewport?.removeEventListener("resize", updateViewport);
    window.visualViewport?.removeEventListener("scroll", updateViewport);
    state?.rootObserver?.disconnect();
    if (!state) return;
    stashPending(state);
    view = null;
    state.listLoading?.cancel();
    state.historyLoading?.cancel();
    state.settings?.close();
    state.modelDrawer?.close();
    state.connectionDrawer?.close();
    state.moreMenu?.close();
    clearInterval(state.elapsedTimer);
    document.removeEventListener("input", state.onPageSearch);
    window.removeEventListener("online", state.onNetwork); window.removeEventListener("offline", state.onNetwork);
    window.removeEventListener("popstate", onLocation); window.removeEventListener("hashchange", onLocation);
  },
});
})();

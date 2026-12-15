/* Tab type: operational — cross-host sessions, delivery receipts and decisions.
 * Shared read-only directory/detail components also enhance Chat after its local list loads.
 * API shapes: docs/agent-bus.md; no bus request is part of the local chat critical path.
 */
(function () {
"use strict";
const API = "/api/agents/";
const THREAD_PAGE = 150;
const STATES = ["busy", "idle", "waiting_on_user", "ended", "no heartbeat"];
function node(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") el.className = value;
    else if (key === "text") el.textContent = value;
    else if (key === "onClick") el.addEventListener("click", value);
    else if (value != null) el.setAttribute(key, value);
  }
  el.append(...children.filter((child) => child != null));
  return el;
}
function hostName(host) { return host === "mac" ? "Mac" : host || "Unknown host"; }
function words(value) { return String(value || "unknown").replace(/[_-]/g, " "); }
function stateOf(session) {
  if (session.state) return session.state;
  if (session.ended_at || ["done", "failed"].includes(session.status)) return "ended";
  if (!session.last_seen) return "no heartbeat";
  return session.status === "running" ? "busy" : "idle";
}
function tone(value) {
  if (["failed", "refused"].includes(value)) return "error";
  if (["waiting_on_user", "needs_human", "waiting_for_human", "recipient_gone", "blocked", "held", "no heartbeat"].includes(value)) return "warn";
  if (["busy", "started", "in_progress"].includes(value)) return "running";
  if (["done", "read", "delivered"].includes(value)) return "ok";
  return "idle";
}
function status(value, label) { return V2.ui.status(tone(value), label || words(value)); }
function badge(text) { return node("span", { class: "agents-badge", text }); }
function time(ts, prefix = "") { return node("span", { class: "agents-time num", title: V2.fmt.abs(ts), text: prefix + V2.fmt.rel(ts) }); }
function sessionHref(address) { return "#/agents?session=" + encodeURIComponent(address); }
function threadHref(thread) { return "#/agents?mode=threads&thread=" + encodeURIComponent(thread); }
function safeUrl(value) {
  try { const url = new URL(value); return ["https:", "http:"].includes(url.protocol) && !url.username && !url.password ? url : null; }
  catch { return null; }
}
function dashboardLink(session) {
  const url = safeUrl(session.dashboard_url);
  if (!url) return null;
  url.hash = session.origin === "chat" || session.origin === "mail"
    ? "/chat?s=" + encodeURIComponent(session.session_id) : "/agents?session=" + encodeURIComponent(session.address);
  return node("a", { class: "btn", href: url.href, target: "_blank", rel: "noopener noreferrer", text: "Open on " + hostName(session.host) + " dashboard" });
}
function distinctParts(parts) {
  const seen = new Set();
  return parts.map((part) => String(part || "").trim()).filter((part) => {
    const key = part.toLowerCase();
    if (!key || seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}
function indexSessions(sessions) {
  const index = new Map();
  for (const session of sessions) {
    const { address } = session;
    if (!index.has(address)) index.set(address, session);
  }
  return index;
}
function identity(address, role, sessions = []) {
  const session = Array.isArray(sessions) ? sessions.find((s) => s.address === address) : sessions.get(address);
  const host = session?.host || String(address || "").replace(/^host:/, "").split("/")[0];
  return distinctParts([hostName(host), role || session?.role || (String(address).startsWith("host:") ? "new boss" : "session"),
    session?.name || (address?.includes("/") ? address.split("/").slice(1).join("/") : "")]).join(" · ");
}
function revision(letter) {
  return letter.revision > 1 ? "updated " + letter.revision + "x, last " + V2.fmt.abs(letter.updated_at) : "";
}
function filters(key, onChange, initial = {}) {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(key) || "{}"); } catch { /* storage is optional */ }
  const values = Object.assign({ host: "", role: "", state: "", project: "", ended: false }, saved, initial);
  const root = node("details", { class: "agents-filters" });
  const summary = node("summary", { text: "Filters" });
  const fields = node("div", { class: "agents-filter-fields" });
  const selects = {};
  function changed() {
    summary.textContent = "Filters" + (Object.values(values).filter(Boolean).length ? " · " + Object.values(values).filter(Boolean).length + " active" : "");
    try { localStorage.setItem(key, JSON.stringify(values)); } catch { /* storage is optional */ }
    onChange(values);
  }
  for (const field of ["host", "role", "state", "project"]) {
    const select = node("select", { "aria-label": "Filter " + field });
    select.addEventListener("change", () => { values[field] = select.value; changed(); });
    selects[field] = select;
    fields.append(node("label", {}, node("span", { text: field[0].toUpperCase() + field.slice(1) }), select));
  }
  const ended = node("input", { type: "checkbox" }); ended.checked = values.ended === true || values.ended === "1";
  values.ended = ended.checked;
  ended.addEventListener("change", () => { values.ended = ended.checked; changed(); });
  const clear = () => {
    Object.assign(values, { host: "", role: "", state: "", project: "", ended: false });
    for (const control of Object.values(selects)) control.value = "";
    ended.checked = false; changed();
  };
  fields.append(node("label", { class: "agents-check" }, ended, node("span", { text: "Show ended" })),
    node("button", { class: "btn ghost", text: "Clear filters", type: "button", onClick: clear }));
  root.append(summary, fields);
  function update(sessions) {
    for (const field of Object.keys(selects)) {
      const options = field === "state" ? STATES : field === "role" ? ["boss", "worker", "pipeline", "human", "subagent"] :
        [...new Set(sessions.map((s) => s[field]).filter(Boolean))].sort();
      if (values[field] && !options.includes(values[field])) options.push(values[field]);
      const select = selects[field];
      const signature = JSON.stringify(options);
      if (select.dataset.options !== signature) {
        select.dataset.options = signature;
        select.replaceChildren(node("option", { value: "", text: "All " + (field === "state" ? "states" : field + "s") }),
          ...options.map((value) => node("option", { value, text: field === "host" ? hostName(value) : words(value) })));
      }
      select.value = values[field];
    }
    summary.textContent = "Filters" + (Object.values(values).filter(Boolean).length ? " · " + Object.values(values).filter(Boolean).length + " active" : "");
  }
  update([]);
  return { root, values, update, clear };
}
function matches(session, values, query = "") {
  return (values.ended || stateOf(session) !== "ended") &&
    ["host", "role", "project"].every((key) => !values[key] || values[key] === session[key]) &&
    (!values.state || stateOf(session) === values.state) &&
    [session.name, session.title, session.address, session.project, session.cwd, session.last_activity].join(" ").toLowerCase().includes(query.toLowerCase());
}
function sessionMeta(session) {
  const state = stateOf(session), role = String(session.role || "").trim().toLowerCase();
  const origin = String(session.origin || "").trim().toLowerCase();
  const implied = (origin === "pipeline" && ["pipeline", "worker"].includes(role)) || (origin === "chat" && role === "human");
  const parts = distinctParts([words(state), session.role || "unknown role", implied ? "" : session.origin || "unknown origin"]);
  return node("span", { class: "agents-meta" }, status(state), ...parts.slice(1).map(badge));
}
function sessionRow(session, href = sessionHref(session.address)) {
  const name = session.name || session.title || session.session_id;
  const link = node("a", { class: "agents-session-row", href, "data-address": session.address },
    node("strong", { class: "agents-name-trunc", title: name, "data-full-name": name, text: name }), sessionMeta(session),
    node("span", { class: "agents-secondary", text: session.project || "No project" }),
    node("span", { class: "agents-secondary", text: session.last_activity || "No activity reported" }));
  if (session.parent) link.append(node("span", { class: "agents-secondary", text: "Parent · " + session.parent }));
  link.append(node("span", { class: "agents-meta" }, time(session.started_at, "Started "), time(session.last_seen, "Seen ")));
  return link;
}
function directory(container, sessions, values, query, clear) {
  container.replaceChildren();
  const selected = sessions.filter((s) => matches(s, values, query));
  if (!selected.length) {
    const filtered = Boolean(query || Object.values(values).some(Boolean) || sessions.length);
    V2.ui.empty(container, { title: filtered ? "No matching sessions" : "No sessions yet",
      body: filtered ? "Change the host, role, state or project, or show ended sessions." : "SantaClaude sessions on each connected host appear here automatically.",
      ...(filtered ? { actionLabel: "Clear filters", onAction: clear } : {}) });
    return;
  }
  for (const host of [...new Set(selected.map((s) => s.host))].sort()) {
    const group = node("section", { class: "agents-host", "data-host": host }, node("h2", { text: hostName(host) }));
    selected.filter((s) => s.host === host).sort((a, b) => (b.last_seen || 0) - (a.last_seen || 0)).forEach((s) => group.append(sessionRow(s)));
    container.append(group);
  }
}
// The PO renders a letter waiting for a non-polling host as state `queued` + `offline_since`; the time is the
// whole point of the chip, so receipts and thread rows share one label.
function receiptLabel(state, offlineSince, reason) {
  if (reason?.startsWith("redirected from ")) return reason;
  if (state === "held" && reason === "idle_cli_session") return "waiting for next prompt";
  return state === "queued" && offlineSince ? "queued (recipient offline since " + V2.fmt.abs(offlineSince) + ")" : words(state);
}
function receiptView(receipt) {
  const label = receiptLabel(receipt.state, receipt.offline_since, receipt.reason);
  const row = node("div", { class: "agents-receipt", "data-state": receipt.state }, status(receipt.state, label),
    node("span", { text: receipt.recipient || "" }));
  if (receipt.reason) row.append(node("span", { text: "Reason: " + receipt.reason }));
  if (receipt.at) row.append(time(receipt.at));
  return row;
}
// Automatic turn_started/turn_ended/etc. events have class "peer". They render as quiet timeline rows,
// not authored progress/note mail cards; revision stays visible.
function isPeer(letter) { return letter.kind_class === "peer"; }
function peerLetterView(letter, sessions = []) {
  const row = node("div", { class: "agents-peer-letter", "data-letter": letter.id, "data-kind": letter.kind, "data-class": "peer" });
  row.append(node("div", { class: "agents-meta" }, node("span", { text: "Peer · " + words(letter.kind) }),
    node("span", { text: identity(letter.from, letter.from_role, sessions) }), time(letter.updated_at || letter.created_at),
    letter.revision > 1 ? node("span", { class: "agents-secondary num", text: revision(letter) }) : null));
  if (letter.text) row.append(node("p", { class: "agents-peer-text", text: letter.text }));
  return row;
}
function letterView(letter, sessions = []) {
  if (isPeer(letter)) return peerLetterView(letter, sessions);
  const article = node("article", { class: "agents-letter", "data-letter": letter.id, "data-kind": letter.kind });
  article.append(node("div", { class: "agents-meta" }, badge(letter.kind),
    node("span", { text: identity(letter.from, letter.from_role, sessions) }), time(letter.created_at), !letter.read_at ? badge("unread") : null),
    node("p", { class: "agents-secondary", text: "To " + identity(letter.to, null, sessions) }),
    node("div", { class: "agents-letter-text", text: letter.text || "" }));
  if (letter.revision > 1) {
    const details = node("details", { "data-disclosure": "revision-" + letter.id, class: "agents-changelog" },
      node("summary", { class: "num", text: revision(letter) }));
    for (const change of letter.changelog || []) details.append(node("p", { class: "agents-secondary", text: V2.fmt.abs(change.at) + " · " + change.kind + " · " + change.summary }));
    article.append(details);
  }
  for (const receipt of letter.receipts || []) article.append(receiptView(receipt));
  if (letter.refs) {
    const refs = node("dl", { class: "agents-metadata" });
    for (const key of ["branch", "sha", "pipeline", "paths"]) {
      if (letter.refs[key]) refs.append(node("dt", { text: key }), node("dd", { class: "mono", text: Array.isArray(letter.refs[key]) ? letter.refs[key].join("\n") : letter.refs[key] }));
    }
    const url = safeUrl(letter.refs.url);
    if (url) refs.append(node("dt", { text: "Reference" }), node("dd", {}, node("a", { href: url.href, target: "_blank", rel: "noopener noreferrer", text: url.href })));
    article.append(refs);
  }
  if (letter.opened_session) article.append(node("a", { class: "agents-inline-link", href: sessionHref(letter.opened_session), text: "Opened session · " + letter.opened_session }));
  return article;
}
function eventView(event) {
  const system = event.type === "system";
  const row = node("div", { class: system ? "agents-system-event" : "agents-peer-event", "data-event": event.name });
  row.append(node("div", { class: "agents-meta" }, node("span", { text: (system ? "System · " : "Peer · ") + words(event.name) }), time(event.at)));
  if (event.from) row.append(node("a", { class: "agents-inline-link", href: sessionHref(event.from), text: event.from }));
  if (event.name === "turn_ended" && event.text) row.append(node("details", { "data-disclosure": "event-" + event.id },
    node("summary", { text: "Recap · " + event.text.slice(0, 120) + (event.text.length > 120 ? "…" : "") }),
    node("p", { class: "agents-letter-text", text: event.text })));
  else if (event.text) row.append(node("p", { text: event.text }));
  return row;
}
// Preserve reading position, disclosure state and keyboard focus when polled data changes.
function replaceContent(container, content) {
  const open = new Set([...container.querySelectorAll("details[open][data-disclosure]")].map((el) => el.dataset.disclosure));
  const focused = container.contains(document.activeElement) ? document.activeElement : null;
  if (focused && ["INPUT", "SELECT", "TEXTAREA"].includes(focused.tagName)) return false;
  const focusKey = focused?.getAttribute("href") || focused?.dataset.action;
  container.replaceChildren(content);
  for (const detail of container.querySelectorAll("details[data-disclosure]")) detail.open = open.has(detail.dataset.disclosure);
  if (focusKey) [...container.querySelectorAll("a, button")].find((el) => (el.getAttribute("href") || el.dataset.action) === focusKey)?.focus({ preventScroll: true });
  return true;
}
function staleBanner(container, stale, lastGood, message) {
  container.hidden = !stale;
  container.textContent = stale ? "Bus offline — showing stale data. Last update: " + (lastGood ? V2.fmt.abs(lastGood) : "not yet received") + (message ? ". " + message : "") : "";
}
function sessionContent(session, onWatch) {
  const root = node("section", { class: "agents-session-detail" }, node("h2", { tabindex: "-1", text: session.name || session.title || session.session_id }), sessionMeta(session));
  if (session.renamed_from?.length) root.append(node("p", { class: "agents-secondary", text: "Renamed from " + session.renamed_from.join(", ") }));
  const dl = node("dl", { class: "agents-metadata" });
  for (const key of ["address", "project", "last_activity", "parent", "cwd", "provider", "model", "pipeline_id", "task_id", "spawn_kind"]) {
    if (session[key]) dl.append(node("dt", { text: words(key) }), node("dd", { text: session[key] }));
  }
  for (const key of ["started_at", "last_seen", "ended_at"]) {
    if (session[key]) dl.append(node("dt", { text: words(key) }), node("dd", {}, time(session[key])));
  }
  root.append(dl);
  const link = dashboardLink(session); if (link) root.append(link);
  if (onWatch) {
    const feedback = node("p", { class: "agents-feedback", role: "status" });
    const actions = node("div", { class: "agents-actions" });
    for (const action of ["watch", "unwatch"]) {
      const button = node("button", { class: "btn", "data-action": action, text: action === "watch" ? "Watch peer" : "Unwatch peer" });
      button.addEventListener("click", () => onWatch(action, button, feedback)); actions.append(button);
    }
    root.append(actions, feedback);
  }
  for (const field of ["watching", "watched_by"]) {
    root.append(node("p", { class: "agents-secondary", text: words(field) + ": " + ((session[field] || []).join(", ") || "none") }));
  }
  root.append(node("h3", { text: "Children" }));
  for (const child of session.children || []) root.append(sessionRow(child));
  if (!session.children?.length) root.append(node("p", { class: "agents-secondary", text: "No child sessions" }));
  root.append(node("h3", { text: "Recent peer events" }));
  for (const event of session.events || []) root.append(eventView(event));
  if (!session.events?.length) root.append(node("p", { class: "agents-secondary", text: "No peer events yet" }));
  root.append(node("h3", { text: "Letters" }));
  for (const letter of session.messages || []) root.append(node("a", { class: "agents-inline-link", href: threadHref(letter.thread), text: letter.subject || letter.kind }), letterView(letter));
  if (!session.messages?.length) root.append(node("p", { class: "agents-secondary", text: "No letters sent or received" }));
  return root;
}
function mountSession(container, address, ctx, options = {}) {
  container.classList.add("agents-ui");
  const banner = node("p", { class: "agents-stale", role: "status" }); banner.hidden = true;
  const body = node("div"); container.append(banner, body);
  const loading = V2.ui.skeleton(body, 6, "text");
  let stopped = false, inFlight = false, lastGood = 0, signature = "";
  async function watch(action, button, feedback) {
    button.disabled = true;
    try {
      await V2.api.post(API + action, { address });
      if (!stopped) feedback.textContent = action === "watch" ? "Watching peer as dashboard-human" : "Peer unwatched for dashboard-human";
    } catch (error) { if (!stopped) feedback.textContent = "Watch action failed: " + error.message; }
    finally { button.disabled = false; }
  }
  async function refresh() {
    if (stopped || inFlight || document.hidden) return;
    inFlight = true;
    try {
      const data = await V2.api.get(API + "session", { address });
      if (stopped) return;
      loading.cancel();
      if (!data.stale) lastGood = Date.now() / 1000;
      staleBanner(banner, data.stale, lastGood);
      const next = JSON.stringify(data);
      if (next !== signature && replaceContent(body, sessionContent(data, options.readOnly ? null : watch))) signature = next;
    } catch (error) {
      if (stopped) return;
      loading.cancel();
      if (!signature) { body.replaceChildren(); V2.ui.error(body, { what: "Couldn't load session", why: error.message, onRetry: refresh }); }
      staleBanner(banner, true, lastGood);
    } finally { inFlight = false; }
  }
  const poll = ctx.poll(refresh, 5000);
  return { stop() { stopped = true; loading.cancel(); poll.stop(); }, refresh };
}

let view = null;
function sessionNameVersion(addresses, sessions) {
  const names = [];
  for (const address of addresses) {
    const s = sessions.get(address);
    if (s) names.push([address, s.host, s.role, s.name]);
  }
  return names;
}
function renderList(state) {
  state.filters.update(state.sessions);
  const { sessions, sessionIndex, mode, query } = state;
  const rows = mode === "threads"
    ? [state.threads.map((t) => [t.thread, t.status, t.receipt_state, t.receipt_reason, t.offline_since, t.unread,
      t.subject, t.from, t.to, t.project, t.updated_at, t.revision]),
      sessionNameVersion(new Set(state.threads.flatMap((t) => [t.from, t.to])), sessionIndex)]
    : sessions.map((s) => [s.address, s.host, s.role, s.origin, stateOf(s), s.name, s.title, s.session_id,
      s.project, s.cwd, s.parent, s.last_activity, s.started_at, s.last_seen]);
  const signature = JSON.stringify([mode, query, state.filters.values, rows]);
  if (state.listSignature === signature) return;
  state.listSignature = signature;
  if (state.mode !== "threads") {
    const content = node("div");
    directory(content, state.sessions, state.filters.values, state.query, () => { state.query = ""; state.ctx.setParams({ q: null }); state.filters.clear(); });
    replaceContent(state.list, content);
    return;
  }
  const content = node("div");
  const f = state.filters.values;
  const threads = state.threads.filter((t) => (!f.project || t.project === f.project) &&
    (!f.host || [t.from, t.to].some((a) => String(a).startsWith(f.host + "/") || a === "host:" + f.host)) &&
    [t.subject, t.project, t.from, t.to].join(" ").toLowerCase().includes(state.query.toLowerCase()));
  for (const thread of threads) {
    const link = node("a", { class: "agents-thread-row", href: threadHref(thread.thread) },
      node("div", { class: "agents-meta" }, status(thread.status), thread.receipt_state ? status(thread.receipt_state, receiptLabel(thread.receipt_state, thread.offline_since, thread.receipt_reason)) : null,
        thread.unread ? badge(thread.unread + " unread") : null),
      node("strong", { text: thread.subject || "Untitled thread" }),
      node("span", { class: "agents-secondary", text: identity(thread.from, null, sessionIndex) + " → " + identity(thread.to, null, sessionIndex) }),
      node("span", { class: "agents-secondary", text: thread.project || "No project" }), time(thread.updated_at));
    if (thread.revision > 1) link.append(node("span", { class: "agents-secondary num", text: revision(thread) }));
    content.append(link);
  }
  if (!threads.length) V2.ui.empty(content, { title: state.threads.length ? "No matching threads" : "No letters yet",
    body: state.threads.length ? "Clear filters to see all conversations." : "Send a letter to a session, or request work on another host.",
    actionLabel: state.threads.length ? "Clear filters" : "Write a letter", onAction: () => state.threads.length ? state.filters.clear() : openComposer(state) });
  replaceContent(state.list, content);
}
function openComposer(state, thread = null) {
  if (state.composer) return;
  const form = node("form", { class: "agents-compose" });
  const to = node("input", { type: "text", required: "", placeholder: "host:master or peer/session-id", "aria-label": "Recipient", list: "agent-recipients" });
  const recipients = node("datalist", { id: "agent-recipients" }, ...["host:master", "host:peer", ...state.sessions.map((s) => s.address)].map((value) => node("option", { value })));
  const project = node("input", { type: "text", "aria-label": "Letter project" });
  const subject = node("input", { type: "text", maxlength: "120", "aria-label": "Subject" });
  const kinds = state.status?.human_kinds?.[thread ? "reply" : "new"] || (thread ? ["answer"] : ["request"]);
  const kind = node("select", { "aria-label": "Letter kind", required: "" }, ...kinds.map((value) => node("option", { value, text: value })));
  const text = node("textarea", { rows: "6", required: "", maxlength: "8000", "aria-label": "Letter text" });
  const feedback = node("p", { role: "status", class: "agents-feedback" });
  if (thread) {
    to.value = String(thread.from).startsWith(state.status?.host + "/") ? (thread.opened_session || thread.to) : thread.from;
    project.value = thread.project || ""; project.readOnly = true; subject.value = thread.subject || ""; kind.value = "answer";
  }
  const draftKey = "santa.v2.agents.draft." + (thread?.thread || "new");
  try { text.value = localStorage.getItem(draftKey) || ""; } catch { /* storage is optional */ }
  text.addEventListener("input", () => { try { localStorage.setItem(draftKey, text.value); } catch { /* storage is optional */ } });
  const send = node("button", { class: "btn primary", type: "submit", text: "Send letter" });
  const close = () => { form.remove(); state.composer = null; state.workspace.classList.remove("is-composing"); state.ctx.actions.querySelector("button")?.focus(); };
  form.append(node("h3", { text: thread ? "Reply as dashboard-human" : "New letter · dashboard-human" }),
    node("label", {}, node("span", { text: "To session or host" }), to), recipients,
    node("label", {}, node("span", { text: "Project (required for new threads)" }), project),
    node("label", {}, node("span", { text: "Subject" }), subject),
    node("label", {}, node("span", { text: "Kind" }), kind), node("label", {}, node("span", { text: "Letter" }), text),
    feedback, node("div", { class: "agents-actions" }, send, node("button", { class: "btn", type: "button", text: "Cancel", onClick: close })));
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (send.disabled) return;
    if (!text.value.trim() || !to.value.trim()) { feedback.textContent = "Enter a recipient and letter."; return; }
    if (!thread && !project.value.trim()) { feedback.textContent = "Choose the project on the receiving host."; project.focus(); return; }
    send.disabled = true; feedback.textContent = "Sending letter…";
    try {
      const result = await V2.api.post(API + "messages", { to: to.value.trim(), kind: kind.value, subject: subject.value.trim(), text: text.value.trim(), by: "dashboard-human", confirmed_action: "messages", project: thread ? thread.project : project.value.trim(), ...(thread ? { thread: thread.thread } : {}) });
      try { localStorage.removeItem(draftKey); } catch { /* storage is optional */ }
      if (view !== state) return;
      feedback.textContent = result.queued ? "Queued — awaiting delivery receipts." : "Accepted — awaiting delivery receipts.";
      text.value = "";
      state.ctx.toast(feedback.textContent, { kind: "ok" });
      await refresh(state);
    } catch (error) { feedback.textContent = "Letter not confirmed: " + error.message + ". Draft kept; check the thread before retrying."; }
    finally { send.disabled = false; }
  });
  state.composer = form;
  state.workspace.classList.add("is-composing");
  state.composeSlot.append(form); text.focus();
}
function goneHost(thread) {
  const address = String(thread.gone_session || "");
  return address.includes("/") ? hostName(address.split("/")[0]) : "the recipient host";
}
const HUMAN_ACTIONS = {
  continue: { label: "Continue", title: "Continue this thread?", confirmLabel: "Continue", done: "Continue recorded",
    body: () => "Allow one more spawn. This can start work on the receiving host." },
  reopen: { label: "Reopen with new boss", title: "Reopen this thread?", confirmLabel: "Reopen", done: "Reopen sent",
    body: (thread) => "Sends the thread digest as a new request to " + goneHost(thread) + "; a fresh boss session will be opened there (one more spawn)." },
  close: { label: "Close thread", title: "Close this thread?", confirmLabel: "Close thread", done: "Thread closed", danger: true,
    body: () => "Stop further automatic spawns on this thread. Existing work is not stopped." },
};
async function humanAction(state, thread, action, button, feedback) {
  const spec = HUMAN_ACTIONS[action];
  if (!await state.ctx.confirm({ title: spec.title, body: spec.body(thread), confirmLabel: spec.confirmLabel,
    cancelLabel: "Keep thread", danger: Boolean(spec.danger) })) return;
  if (state !== view) return;
  button.disabled = true;
  try {
    await V2.api.post(API + "threads/" + action, { thread: thread.thread,
      by: "dashboard-human", confirmed_action: action });
    feedback.textContent = spec.done;
    await refreshDetail(state);
    // the new status re-renders the detail: report in the feedback line that is on screen now
    (state.detailBody.querySelector(".agents-feedback") || feedback).textContent = spec.done;
  } catch (error) { feedback.textContent = "Action not confirmed: " + error.message; }
  finally { button.disabled = false; }
}
// Manual read acknowledges the fetched revisions across the thread. A body replaced after the fetch stays unread.
function unreadForMe(state, data) {
  const host = state.status?.host;
  return (data.messages || []).filter((m) => !m.read_at && !m.queued && host &&
    (m.to_host === host || m.to === "host:" + host || String(m.to || "").startsWith(host + "/")));
}
async function markRead(state, letters, button, feedback) {
  if (state !== view || !letters.length) return;
  button.disabled = true;
  try {
    await V2.api.post(API + "read", { ids: letters.map((m) => m.id),
      routes: Object.fromEntries(letters.map((m) => [m.id, { recipient: m.to, route_version: m.route_version || 1,
        body_rev: m.body_rev || m.revision || 1, reply_counterparty: m.from }])),
      revisions: Object.fromEntries(letters.map((m) => [m.id, Number(m.revision) || 1])) });
    await refreshDetail(state);
    // the refresh may have re-rendered the detail: report in the feedback line that is on screen now
    (state.detailBody.querySelector(".agents-feedback") || feedback).textContent = "Marked read";
  } catch (error) { feedback.textContent = "Read not confirmed: " + error.message; }
  finally { button.disabled = false; }
}
function threadContent(state, data) {
  const thread = data.thread;
  const content = node("section", { class: "agents-thread-detail" }, node("h2", { tabindex: "-1", text: thread.subject || "Untitled thread" }),
    node("div", { class: "agents-meta" }, status(thread.status), node("span", { text: thread.project || "No project" })));
  if (thread.status === "recipient_gone" && thread.gone_session) {
    content.append(node("p", { class: "agents-secondary agents-gone", "data-gone": thread.gone_session },
      node("span", { text: "recipient " + thread.gone_session + " ended " }), thread.gone_since ? time(thread.gone_since) : null));
  }
  if (thread.opened_session) content.append(node("a", { class: "agents-inline-link", href: sessionHref(thread.opened_session), text: "Opened session · " + thread.opened_session }));
  const feedback = node("p", { class: "agents-feedback", role: "status" });
  const actions = node("div", { class: "agents-actions" });
  const humanActions = ["needs_human", "waiting_for_human"].includes(thread.status) ? ["continue", "close"] :
    thread.status === "recipient_gone" ? ["reopen", "close"] : [];
  if (humanActions.length) {
    for (const action of humanActions) {
      const button = node("button", { class: "btn" + (action === "close" ? "" : " primary"), "data-action": action, text: HUMAN_ACTIONS[action].label });
      button.addEventListener("click", () => humanAction(state, thread, action, button, feedback)); actions.append(button);
    }
  }
  const unread = unreadForMe(state, data);
  if (unread.length) {
    const button = node("button", { class: "btn", "data-action": "mark-read", text: "Mark read" });
    button.addEventListener("click", () => markRead(state, unread, button, feedback)); actions.append(button);
  }
  actions.append(node("button", { class: "btn", "data-action": "reply", text: "Reply", onClick: () => openComposer(state, thread) }));
  content.append(actions, feedback);
  const timeline = node("div", { class: "agents-timeline" });
  const entries = [...(data.messages || []).map((item) => ({ item, letter: true })), ...(data.events || []).map((item) => ({ item, letter: false }))]
    .sort((a, b) => (a.letter ? a.item.created_at : a.item.at) - (b.letter ? b.item.created_at : b.item.at));
  const limit = state.threadLimit.get(thread.thread) ?? THREAD_PAGE;
  const earlier = Math.max(0, entries.length - limit);
  if (earlier) {
    timeline.append(node("button", { class: "btn", type: "button", "data-action": "show-earlier",
      text: "Show earlier (" + earlier + " remaining)", onClick: () => {
        state.threadLimit.set(thread.thread, limit + THREAD_PAGE);
        replaceContent(state.detailBody, threadContent(state, data));
      } }));
  }
  for (let i = earlier; i < entries.length; i++) {
    const { item, letter } = entries[i];
    timeline.append(letter ? letterView(item, state.sessionIndex) : eventView(item));
  }
  if (!entries.length) timeline.append(node("p", { class: "agents-secondary", text: "No letters or events yet" }));
  content.append(timeline);
  return content;
}
function detailVersion(state, data) {
  const t = data.thread, messages = data.messages || [], events = data.events || [];
  const edge = (m) => m && [m.id, m.revision, m.read_at, m.updated_at];
  const addresses = new Set();
  for (const m of messages) {
    addresses.add(m.from);
    if (!isPeer(m)) addresses.add(m.to);
  }
  return JSON.stringify([t.thread, t.status, t.updated_at, t.count, t.unread, t.needs_human, t.waiting_human, t.closed_at,
    t.subject, t.project, t.gone_session, t.gone_since, t.opened_session, t.from, t.to, state.status?.host,
    messages.length, edge(messages[0]), edge(messages.at(-1)), events.length, events.at(-1)?.id,
    sessionNameVersion(addresses, state.sessionIndex)]);
}
function sameMessageState(before, after) {
  if (before.length !== after.length) return false;
  return after.every((m, i) => {
    const old = before[i];
    if (m.id !== old.id || m.revision !== old.revision || m.read_at !== old.read_at || m.updated_at !== old.updated_at ||
        m.queued !== old.queued || m.opened_session !== old.opened_session) return false;
    const receipts = m.receipts || [], previous = old.receipts || [];
    return receipts.length === previous.length && receipts.every((r, j) => {
      const p = previous[j];
      return r.at === p.at && r.state === p.state && r.recipient === p.recipient &&
        r.offline_since === p.offline_since && r.reason === p.reason;
    });
  });
}
async function refreshDetail(state) {
  if (state !== view || !state.thread || state.detailLoading || document.hidden) return;
  state.detailLoading = true;
  try {
    const data = await V2.api.get(API + "thread", { thread: state.thread });
    // The local host decides which letters this view may mark read; the list poll may not have loaded it yet.
    if (!state.status?.host) state.status = await V2.api.get(API + "status").catch(() => state.status);
    if (state !== view) return;
    state.detailSkeleton?.cancel();
    const signature = detailVersion(state, data);
    if (signature !== state.detailSignature || !sameMessageState(state.detailMessages, data.messages || [])) {
      if (replaceContent(state.detailBody, threadContent(state, data))) {
        state.detailSignature = signature;
        state.detailMessages = data.messages || [];
      }
    }
    if (!data.stale) state.detailGood = Date.now() / 1000;
    staleBanner(state.detailBanner, data.stale, state.detailGood);
  } catch (error) {
    if (state !== view) return;
    state.detailSkeleton?.cancel();
    staleBanner(state.detailBanner, true, state.detailGood, error.message);
  } finally { state.detailLoading = false; }
}
async function refresh(state) {
  if (state !== view || state.loading || document.hidden) return;
  state.loading = true;
  try {
    const statusData = await V2.api.get(API + "status");
    if (state !== view) return;
    state.status = statusData;
    if (!statusData.configured || !statusData.enabled) {
      state.skeleton.cancel(); state.banner.hidden = false; state.banner.textContent = "Agent bus is off. Local chat works as usual.";
      state.workspace.hidden = true; return;
    }
    state.workspace.hidden = false;
    const results = await Promise.allSettled([V2.api.get(API + "sessions", { limit: 200 }), V2.api.get(API + "threads", { limit: 50 })]);
    if (state !== view) return;
    state.skeleton.cancel();
    let stale = !statusData.po_reachable;
    const errors = [];
    results.forEach((result, index) => {
      if (result.status === "fulfilled") {
        if (index) state.threads = result.value.threads || [];
        else {
          state.sessions = result.value.sessions || [];
          state.sessionIndex = indexSessions(state.sessions);
        }
        stale ||= Boolean(result.value.stale);
      } else { stale = true; errors.push(result.reason.message); }
    });
    if (!stale) state.lastGood = Date.now() / 1000;
    staleBanner(state.banner, stale, state.lastGood, errors.join("; "));
    if (statusData.mail_error) {
      state.banner.hidden = false;
      state.banner.textContent += (stale ? ". " : "") + statusData.mail_error;
    }
    state.ctx.setFreshness(state.lastGood, { stale });
    renderList(state);
  } catch (error) {
    if (state !== view) return;
    state.skeleton.cancel();
    if (error.data?.configured === false) {
      state.banner.hidden = false; state.banner.textContent = "Agent bus is off. Local chat works as usual."; state.workspace.hidden = true;
    } else staleBanner(state.banner, true, state.lastGood, error.message);
  } finally { state.loading = false; }
}
function mount(host, ctx) {
  host.classList.add("t-agents", "agents-ui");
  const banner = node("p", { class: "agents-stale", role: "status" }); banner.hidden = true;
  const list = node("div", { class: "agents-list" });
  const detailBody = node("div"), detailBanner = node("p", { class: "agents-stale", role: "status" }); detailBanner.hidden = true;
  const composeSlot = node("div");
  const mode = ctx.params.mode === "threads" || ctx.params.thread ? "threads" : "directory";
  const nav = node("nav", { class: "agents-tabs", "aria-label": "Agents views" },
    node("a", { class: "btn" + (mode === "directory" ? " is-selected" : ""), href: "#/agents", text: "Directory", "aria-current": mode === "directory" ? "page" : null }),
    node("a", { class: "btn" + (mode === "threads" ? " is-selected" : ""), href: "#/agents?mode=threads", text: "Threads", "aria-current": mode === "threads" ? "page" : null }));
  const sidebar = node("section", { class: "agents-list-pane" }, nav);
  const detail = node("section", { class: "agents-detail-pane" });
  const workspace = node("div", { class: "agents-workspace" }, sidebar, detail);
  const state = { host, ctx, mode, banner, workspace, list, detailBody, detailBanner, composeSlot, sessions: [], threads: [], query: ctx.params.q || "", lastGood: 0,
    thread: ctx.params.thread, session: ctx.params.session, detailGood: 0, sessionIndex: new Map(), threadLimit: new Map() };
  view = state;
  const initial = {};
  for (const key of ["host", "role", "state", "project", "ended"]) if (key in ctx.params) initial[key] = ctx.params[key];
  state.filters = filters("santa.v2.agents.filters", (values) => {
    ctx.setParams({ ...values, ended: values.ended ? "1" : null }, { replace: true }); renderList(state);
  }, initial);
  if (mode === "threads") {
    for (const field of ["role", "state"]) state.filters.root.querySelector('[aria-label="Filter ' + field + '"]').closest("label").hidden = true;
    state.filters.root.querySelector(".agents-check").hidden = true;
  }
  sidebar.append(state.filters.root, list);
  if (state.session || state.thread) {
    workspace.classList.add("has-detail");
    detail.append(node("a", { class: "btn agents-back", href: mode === "threads" ? "#/agents?mode=threads" : "#/agents", text: "Back to " + (mode === "threads" ? "threads" : "directory") }), detailBanner, detailBody, composeSlot);
    if (state.session) state.sessionView = mountSession(detailBody, state.session, ctx);
    else { state.detailSkeleton = V2.ui.skeleton(detailBody, 6, "text"); ctx.poll(() => refreshDetail(state), 5000); }
  } else {
    detail.append(node("p", { class: "agents-secondary agents-select-hint", text: "Choose a session or thread to inspect its activity." }), composeSlot);
  }
  ctx.actions.append(node("button", { class: "btn", text: "Write a letter", onClick: () => { workspace.classList.add("is-composing"); openComposer(state); } }));
  host.append(pinnedBar(ctx), banner, workspace);
  state.skeleton = V2.ui.skeleton(list, 5, "text");
  state.onSearch = (event) => { if (event.target.id === "page-search") { state.query = event.target.value; renderList(state); } };
  document.addEventListener("input", state.onSearch);
  state.onPop = () => { if (location.hash.startsWith("#/agents")) window.dispatchEvent(new Event("hashchange")); };
  window.addEventListener("popstate", state.onPop);
  ctx.poll(() => refresh(state), 5000);
}
function pinnedBar(ctx) {
  const select = node("select", { class: "agents-pinned-select", "aria-label": "Default Pinned", disabled: "disabled" },
    node("option", { value: "", text: "None (auto)" }));
  const bar = node("section", { class: "agents-pinned-bar", "aria-label": "Default Pinned" },
    node("label", { class: "agents-pinned-label" }, node("strong", { text: "Default Pinned" }), select),
    node("span", { class: "caption agents-secondary", text: "Pinned job card used by default for Boss & Agent Mail handoffs" }),
    node("a", { class: "btn ghost sm", href: "#/pool", text: "Edit Pinned Cards →" }));
  let current = "";
  V2.api.get("/api/pools/config").then((d) => {
    current = (d.pinned && d.pinned.default_boss) || "";
    for (const label of d.pinned_labels || []) select.append(node("option", { value: label, text: label }));
    select.value = current;
    select.disabled = false;
  }).catch((e) => ctx.toast("Cannot load pinned cards: " + e.message, { kind: "error" }));
  select.addEventListener("change", async () => {
    select.disabled = true;
    try {
      await V2.api.post("/api/pools/default-pinned", { default_pinned: select.value || null });
      current = select.value;
      ctx.toast("Saved Default Pinned: " + (select.value || "None"), { kind: "ok" });
    } catch (e) {
      select.value = current;
      ctx.toast("Default Pinned not saved: " + e.message, { kind: "error" });
    } finally { select.disabled = false; }
  });
  return bar;
}
V2.agents = { filters, matches, stateOf, sessionMeta, hostName, sessionRow, mountSession };
V2.register({ id: "agents", title: "Agents", group: "Work", keys: "a", purpose: "See who is working, follow letters and resolve blocked handoffs.", mount,
  unmount() {
    const state = view; view = null;
    if (!state) return;
    state.skeleton?.cancel(); state.detailSkeleton?.cancel(); state.sessionView?.stop();
    document.removeEventListener("input", state.onSearch);
    window.removeEventListener("popstate", state.onPop);
  },
});
})();

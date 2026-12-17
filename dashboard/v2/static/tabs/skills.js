/* Tab type: admin-info — Skill fleet & JIT inventory, read-only (DESIGN.md §1).
 *
 * Parity with dashboard/static/svc-skills.js + svc-skills.css + dashboard/svc_skills.py,
 * rebuilt on the V2 API (hash routes, ctx.poll, V2.ui.*):
 *   ?view=fleet      KPIs, per-machine summary (gaps / last push), this Mac's status counts,
 *                    conflicts (detail drawer), shares, resolve probe (threshold from the
 *                    server, 0.52 fallback), JIT inject ranking, per-skill coverage
 *   ?view=inventory  central skills vs this Mac: status chips with counts + English tooltips,
 *                    page search ("q"), sortable table, detail drawer, local-only skills
 * Read-only by contract — share grant/revoke, conflict resolve and forget are NOT offered.
 *
 * Helpers implemented locally (not part of the V2 API): el() DOM builder, KPI strip,
 * status filter chips with counts, resolve score bars, copy-to-clipboard, kv drawer rows.
 */
(function () {
"use strict";

const VIEW_DEFAULT = "fleet";
const POLL_MS = 30000; // server caches upstream reads ~20 s (svc_skills.CACHE_TTL_S)
const INJECT_MIN_FALLBACK = 0.52; // only used when the server omits inject_threshold
const GLYPH = { ok: "●", warn: "▲", error: "■", idle: "○" };

/* Local sync status → V2 status state + word + explanation (strings kept from the old tab). */
const STATUS_INFO = {
  "synced":        { state: "ok",    word: "synced",        tip: "This Mac pushed it and it matches central" },
  "pending":       { state: "warn",  word: "pending",       tip: "Edited locally after the last push — the next skill-sync round will push it" },
  "drift":         { state: "error", word: "drift",         tip: "Central does not match this Mac's last push" },
  "local-missing": { state: "error", word: "local missing", tip: "Pushed once, but the SKILL.md is gone locally" },
  "learned":       { state: "idle",  word: "learned",       tip: "auto-learned (~/.santawork/skills/learned)" },
  "central-only":  { state: "idle",  word: "central only",  tip: "In central but not pushed by this Mac's skill-sync" },
};
const STATUS_ORDER = ["synced", "pending", "drift", "local-missing", "learned", "central-only"];
const STATE_RANK = { error: 0, warn: 1, ok: 2, idle: 3 };

const st = {
  view: VIEW_DEFAULT,
  data: null,       // last good payload for the active view
  raw: "",          // its JSON — identical payloads skip the re-render (keeps focus)
  resolve: null,    // { q, limit, r?, error?, loading? } — survives poll re-renders
  haveData: false,
};

let body = null;      // tab content container
let ctxRef = null;
let firstLoad = true;
let searchTimer = null;
let detailSeq = 0;
const cleanup = [];

/* ── local helpers ─────────────────────────────────────────────────────────── */

/** DOM builder, same shape as the shell's internal one (not exported by app.js). */
function el(tag, attrs) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const k of Object.keys(attrs)) {
      const v = attrs[k];
      if (v == null) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.slice(0, 2) === "on") node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v);
    }
  }
  for (let i = 2; i < arguments.length; i++) {
    const c = arguments[i];
    if (c == null) continue;
    node.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
  return node;
}

/** V2 status for a local sync status key, explanation as tooltip. */
function statusOf(key) {
  const info = STATUS_INFO[key] || { state: "idle", word: key, tip: "" };
  const s = V2.ui.status(info.state, info.word);
  if (info.tip) s.title = info.tip;
  return s;
}

function sect(title, extra) {
  const w = el("div", { class: "sect" }, el("h2", { class: "sect-title", text: title }));
  if (extra) w.append(extra);
  return w;
}

function caption(text, title) {
  return el("p", { class: "caption", text: text, title: title || null });
}

/** Relative-time cell: "3 min ago" with the absolute timestamp in the tooltip. */
function tsCell(ts, extraTitle) {
  if (!ts) return el("span", { class: "caption", text: "never", title: "no JIT injection recorded in the window" });
  const t = [V2.fmt.abs(ts)];
  if (extraTitle != null) t.push("score " + extraTitle);
  return el("span", { text: V2.fmt.rel(ts), title: t.join(" · ") });
}

/** "unavailable" note for one fleet widget — the rest of the page keeps rendering. */
function unavail(what, reason) {
  return el("div", { class: "unavail" },
    V2.ui.status("warn", "unavailable"),
    el("div", {}, el("strong", { text: what + ": " }), el("span", { class: "secondary", text: reason })));
}

function metaItem(label, value, mono, title) {
  return el("span", { class: "mi" },
    el("span", { class: "caption", text: label + " " }),
    el("span", { class: mono ? "mono" : "", text: value, title: title || null }));
}

function kvRow(dl, label, valueNode) {
  dl.append(el("dt", { text: label }));
  const dd = el("dd");
  if (valueNode) dd.append(valueNode);
  dl.append(dd);
  return dd;
}

function copyText(text, okMsg) {
  const fail = () => ctxRef.toast("Copy blocked — select the text manually", { kind: "error" });
  if (V2.copyText) {
    V2.copyText(text).then(() => ctxRef.toast(okMsg, { kind: "ok" }), fail);
  } else fail();
}

function applySort(rows, key, dir, valFn) {
  if (!key) return rows;
  const m = dir === "desc" ? -1 : 1;
  rows.sort((a, b) => {
    const va = valFn(a), vb = valFn(b);
    return va < vb ? -1 * m : va > vb ? 1 * m : 0;
  });
  return rows;
}

/* ── registration ──────────────────────────────────────────────────────────── */

V2.register({
  id: "skills",
  title: "Skills",
  group: "Knowledge",
  keys: "i",
  purpose: "Which skills exist, how far this Mac has drifted from central, and what the prompt hook injects.",
  mount(host, ctx) {
    ctxRef = ctx;
    firstLoad = true;
    body = el("section", { class: "t-skills" });
    host.append(body);

    buildActions(ctx);
    st.view = ctx.params.view === "inventory" ? "inventory" : VIEW_DEFAULT;
    syncSeg();

    const input = document.getElementById("page-search");
    const onSearch = () => {
      clearTimeout(searchTimer);
      // the shell writes ctx.params.q ~250 ms after input; re-render after that lands
      searchTimer = setTimeout(() => { if (st.data) render(); }, 350);
    };
    input.addEventListener("input", onSearch);
    cleanup.push(() => input.removeEventListener("input", onSearch));

    ctx.poll(load, POLL_MS);
  },
  unmount() {
    detailSeq++;
    clearTimeout(searchTimer);
    while (cleanup.length) cleanup.pop()();
    body = null;
    ctxRef = null;
    st.data = null;
    st.raw = "";
    st.resolve = null;
    st.haveData = false;
    firstLoad = true;
  },
  navMeta(shared) {
    // Service status shape from /api/status services.skill_resolver.
    return Promise.resolve(shared ? shared.status : V2.api.get("/api/status")).then((s) => {
      const raw = s.services && s.services.skill_resolver;
      const svc = typeof raw === "string" ? { status: raw, latency_ms: null } : raw;
      if (!svc || svc.status === "unknown") return { state: "idle", text: "probing" };
      if (svc.status === "online") {
        const prefix = svc.storage_role === "host" ? "Host · "
                     : svc.storage_role === "client" ? "Client · "
                     : svc.storage_role === "local" ? "Local · " : "";
        const lat = svc.latency_ms == null ? (prefix ? prefix.slice(0, -3) : "online") : (prefix + svc.latency_ms + " ms");
        return { state: "ok", text: lat };
      }
      return { state: "error", text: svc.storage_role === "client" ? "host offline" : "offline" };
    }).catch(() => ({ state: "error", text: "offline" }));
  },
});

/* ── page actions: fleet/inventory toggle + refresh ────────────────────────── */

let segFleet = null, segInv = null;

function buildActions(ctx) {
  ctx.actions.textContent = "";
  const seg = el("div", { class: "seg", role: "group", "aria-label": "Skills view" });
  segFleet = el("button", { class: "btn sm", type: "button", "aria-pressed": "false", text: "Fleet" });
  segInv = el("button", { class: "btn sm", type: "button", "aria-pressed": "false", text: "Inventory" });
  segFleet.addEventListener("click", () => setView("fleet", ctx));
  segInv.addEventListener("click", () => setView("inventory", ctx));
  seg.append(segFleet, segInv);
  const refresh = el("button", { class: "btn sm", type: "button", text: "Refresh" });
  refresh.addEventListener("click", () => { firstLoad = false; load().catch(() => {}); });
  const clearStats = el("button", { class: "btn sm danger", type: "button", text: "Clear Inject Stats" });
  clearStats.addEventListener("click", async () => {
    const ok = await ctx.confirm({ title: "Clear inject stats?", body: "Resets the JIT injection counters to zero (old transcripts stop counting).", confirmLabel: "Clear Stats", cancelLabel: "Cancel", danger: true });
    if (!ok) return;
    try {
      await V2.api.post("/api/svc/skills/clear_stats", {});
      ctx.toast("Inject stats cleared.", { kind: "ok" });
      firstLoad = true;
      load().catch(() => {});
    } catch (err) { ctx.toast(String((err && err.message) || err), { kind: "error" }); }
  });
  const clearCentral = el("button", { class: "btn sm danger", type: "button", text: "Clear Central Skills" });
  clearCentral.addEventListener("click", async () => {
    const ok = await ctx.confirm({ title: "Clear all central skills?", body: "Deletes every skill from the central store, the local sync state and learned skills. This cannot be undone.", confirmLabel: "Clear All Skills", cancelLabel: "Cancel", danger: true });
    if (!ok) return;
    try {
      const res = await V2.api.post("/api/svc/skills/clear_central", {});
      ctx.toast("Central skills cleared (" + (res && res.deleted != null ? res.deleted : 0) + " deleted).", { kind: "ok" });
      firstLoad = true;
      load().catch(() => {});
    } catch (err) { ctx.toast(String((err && err.message) || err), { kind: "error" }); }
  });
  ctx.actions.append(seg, refresh, clearStats, clearCentral);
  ctx.actions.append(seg, refresh, clearStats);
}

function syncSeg() {
  if (segFleet) segFleet.setAttribute("aria-pressed", String(st.view === "fleet"));
  if (segInv) segInv.setAttribute("aria-pressed", String(st.view === "inventory"));
}

function setView(view, ctx) {
  if (st.view === view) return;
  st.view = view;
  ctx.setParams({ view: view === VIEW_DEFAULT ? "" : view }, { replace: true });
  syncSeg();
  ctx.announce(view === "inventory" ? "Inventory view" : "Fleet view");
  st.data = null;
  st.raw = "";
  st.haveData = false;
  firstLoad = true;
  load().catch(() => {});
}

/* ── loading ───────────────────────────────────────────────────────────────── */

async function load() {
  const sk = firstLoad ? skeleton(body, 6) : null;
  try {
    const path = st.view === "inventory" ? "/api/svc/skills/inventory" : "/api/svc/skills/overview";
    const data = await V2.api.get(path);
    const raw = JSON.stringify(data);
    firstLoad = false;
    if (sk) sk.cancel();
    if (raw !== st.raw || !st.haveData) {
      st.data = data;
      st.raw = raw;
      st.haveData = true;
      render();
    }
    ctxRef.setFreshness(freshnessTs(data) || Date.now() / 1000);
  } catch (e) {
    firstLoad = false;
    if (sk) sk.cancel();
    if (!st.haveData && body) {
      body.textContent = "";
      errBox(body, { what: "Couldn't load skills", why: e.message, onRetry: () => { firstLoad = true; load().catch(() => {}); } });
    }
    throw e; // the poller marks freshness stale and backs off
  }
}

function freshnessTs(d) {
  if (!d) return null;
  if (st.view === "inventory") return d.fetched_at || null;
  return Math.max(d.central && d.central.fetched_at || 0, d.fleet && d.fleet.fetched_at || 0) || null;
}

function render() {
  if (!body) return;
  try {
    body.textContent = ""; // full re-render; poll no-op re-renders are skipped via st.raw
    if (st.view === "inventory") renderInventory();
    else renderFleet();
  } catch (e) {
    // a render bug must never leave a silent half-page
    body.textContent = "";
    errBox(body, { what: "Couldn't render the skills view", why: e.message,
      onRetry: () => { firstLoad = true; load().catch(() => {}); } });
    throw e; // poller: stale marker + backoff
  }
}

/* Local empty/error/skeleton builders. app.js's V2.ui.empty / V2.ui.error / V2.ui.skeleton
 * carry the same `el`-parameter shadowing bug as V2.ui.table (the container parameter hides
 * the module's el() DOM builder, so the first el("div", …) call throws "el is not a function").
 * Markup mirrors the shell's classes so base.css styles them identically. */
function emptyBox(host, o) {
  o = o || {};
  const box = el("div", { class: "v2-empty", role: "status" },
    el("div", { class: "v2-empty-title", text: o.title || "Nothing here yet" }));
  if (o.body) box.append(el("p", { class: "v2-empty-body", text: o.body }));
  if (o.actionLabel && o.onAction) box.append(el("button", { class: "btn", text: o.actionLabel, onclick: o.onAction }));
  host.append(box);
  return box;
}

function errBox(host, o) {
  const box = el("div", { class: "v2-error", role: "alert" });
  box.append(V2.ui.status("error", "Error"));
  box.append(el("div", { class: "v2-error-title", text: (o && o.what) || "Something failed" }));
  if (o && o.why) box.append(el("p", { class: "v2-error-why", text: o.why }));
  if (o && o.onRetry) box.append(el("button", { class: "btn", text: "Retry", onclick: o.onRetry }));
  host.append(box);
  return box;
}

function skeleton(host, rows) {
  const n = Math.max(1, rows || 5);
  const state = { timer: null, box: null };
  state.timer = setTimeout(() => {
    const box = el("div", { class: "v2-skeleton", "aria-hidden": "true" },
      el("div", { class: "sk-head" }));
    for (let i = 0; i < n; i++) box.append(el("div", { class: "sk-line" }));
    state.box = box;
    host.setAttribute("aria-busy", "true");
    host.append(box);
  }, 300);
  return {
    cancel() {
      clearTimeout(state.timer);
      if (state.box) state.box.remove();
      host.removeAttribute("aria-busy");
    },
  };
}

/* Local table builder. app.js's V2.ui.table crashes on any non-empty row set: its `el`
 * container parameter shadows the module's el() DOM builder, so the first `el("div", …)`
 * after the empty-rows early-return throws "el is not a function" (app.js:382). This
 * mirrors V2.ui.table's behaviour and markup (same classes so base.css styles it):
 * sticky header, sortable columns with aria-sort, persisted density via V2.ui.menu,
 * j/k row navigation, Enter → onOpen, hover-revealed row actions, emptyState. */
function tbl(host, opts) {
  const o = opts || {};
  const storeKey = "santa.v2.density." + (o.name || host.id || "default");
  const columns = o.columns || [];
  const keyOf = o.rowKey || ((row, i) => String(row.id != null ? row.id : i));

  function density() {
    try { return localStorage.getItem(storeKey) || o.density || "regular"; }
    catch { return o.density || "regular"; }
  }
  function densityLabel(d) { return d.charAt(0).toUpperCase() + d.slice(1); }

  host.textContent = "";
  if (!o.rows || !o.rows.length) {
    emptyBox(host, o.emptyState || { title: "No rows" });
    return;
  }

  const bar = el("div", { class: "v2-tablebar" });
  const barRight = el("div", {});
  const densityBtn = el("button", { class: "btn ghost sm", text: densityLabel(density()) + " ▾" });
  densityBtn.addEventListener("click", () => {
    V2.ui.menu(densityBtn, ["compact", "regular", "relaxed"].map((d) => ({
      label: densityLabel(d),
      checked: d === density(),
      onSelect() { try { localStorage.setItem(storeKey, d); } catch { /* in-memory only */ } tbl(host, o); },
    })));
  });
  barRight.append(densityBtn);
  bar.append(barRight);

  const wrap = el("div", { class: "v2-table-wrap" });
  const table = el("table", { class: "v2-table", "data-density": density() });
  const thead = el("thead");
  const tbody = el("tbody");
  table.append(thead, tbody);
  wrap.append(table);
  host.append(bar, wrap);

  const hrow = el("tr");
  for (const col of columns) {
    const th = el("th", {
      class: (col.align === "right" || col.align === "num" ? "num " : "") + (col.mono ? "mono" : ""),
      style: col.width ? "width:" + col.width : null,
      scope: "col",
    });
    if (o.onSort && col.key) {
      const sorted = o.sort && o.sort.key === col.key;
      th.setAttribute("aria-sort", sorted ? (o.sort.dir === "asc" ? "ascending" : "descending") : "none");
      const btn = el("button", { class: "th-sort" },
        el("span", { text: col.label }),
        el("span", { class: "chev", "aria-hidden": "true", text: sorted ? (o.sort.dir === "asc" ? "↑" : "↓") : "" }));
      btn.addEventListener("click", () => {
        o.onSort(col.key, sorted && o.sort.dir === "asc" ? "desc" : "asc");
      });
      th.append(btn);
    } else {
      th.append(el("span", { text: col.label }));
    }
    hrow.append(th);
  }
  if (o.rowActions && o.rowActions.length) {
    hrow.append(el("th", { class: "col-actions" }, el("span", { class: "sr-only", text: "Row actions" })));
  }
  thead.append(hrow);

  o.rows.forEach((row, i) => {
    const key = keyOf(row, i);
    const tr = el("tr", { tabindex: "0", "data-key": key });
    for (const col of columns) {
      const td = el("td", {
        class: (col.align === "right" || col.align === "num" ? "num " : "") + (col.mono ? "mono" : ""),
      });
      let out = col.render ? col.render(row, row) : row[col.key];
      if (out == null) out = "—";
      td.append(out.nodeType ? out : document.createTextNode(String(out)));
      tr.append(td);
    }
    if (o.rowActions && o.rowActions.length) {
      const td = el("td", { class: "col-actions" });
      const holder = el("span", { class: "row-actions" });
      for (const act of o.rowActions) {
        holder.append(el("button", {
          class: "row-action" + (act.danger ? " danger" : ""),
          "aria-label": act.label + " — row " + key,
          onclick: (ev) => { ev.stopPropagation(); act.onRun(row); },
          text: act.label,
        }));
      }
      td.append(holder);
      tr.append(td);
    }
    tbody.append(tr);
  });

  wrap.addEventListener("keydown", (ev) => {
    if (ev.key !== "j" && ev.key !== "k" && ev.key !== "Enter") return;
    if (ev.target.tagName === "INPUT" || ev.target.tagName === "BUTTON") return;
    const rows = Array.from(tbody.querySelectorAll("tr"));
    if (!rows.length) return;
    const idx = rows.indexOf(document.activeElement);
    if (ev.key === "Enter") {
      if (idx >= 0 && o.onOpen) { ev.preventDefault(); o.onOpen(o.rows[idx]); }
      return;
    }
    ev.preventDefault();
    const next = ev.key === "j" ? Math.min(rows.length - 1, idx + 1) : Math.max(0, (idx < 0 ? 0 : idx - 1));
    rows[next].focus();
    rows[next].scrollIntoView({ block: "nearest" });
  });
}

/* ══ FLEET VIEW ══════════════════════════════════════════════════════════════ */

function kpi(n, label, state, title) {
  const box = el("div", { class: "kpi" });
  if (state) box.dataset.state = state;
  if (title) box.title = title;
  const v = el("div", { class: "v" });
  if (state) v.append(el("span", { class: "glyph", "aria-hidden": "true", text: GLYPH[state] }));
  v.append(el("span", { text: n == null ? "—" : String(n) }));
  box.append(v, el("div", { class: "l", text: label }));
  return box;
}

/** Per-machine rows: gaps counted from the listed skills; last push = first skill the
 *  server lists with that machine as last editor (f.skills is pre-sorted newest first). */
function machineRows(f) {
  const lastPush = {};
  for (const s of f.skills || []) {
    if (s.last_client_id && !(s.last_client_id in lastPush)) lastPush[s.last_client_id] = s.committed_at || null;
  }
  const gaps = {};
  for (const s of f.skills || []) {
    for (const cid of Object.keys(s.held_by || {})) {
      if (s.held_by[cid] === false) gaps[cid] = (gaps[cid] || 0) + 1;
    }
  }
  return (f.client_ids || []).map((cid) => {
    const cl = (f.clients || []).find((c) => c.client_id === cid) || {};
    return { cid, generation: cl.generation, skills: cl.skills_count, missing: gaps[cid] || 0,
             lastPush: lastPush[cid] || null, updated: cl.updated_at || null };
  }).sort((a, b) => b.missing - a.missing || a.cid.localeCompare(b.cid));
}

function missCell(n) {
  if (!n) return el("span", { class: "caption", text: "0" });
  return el("span", { class: "missnum", text: V2.fmt.num(n), title: "skills missing on this Mac (coverage gap)" });
}

function thisMacPanel(loc) {
  const p = el("div", { class: "panel" });
  const head = el("div", { class: "metarow" },
    el("strong", { text: loc.client_id || "santaclaude" }),
    el("span", { class: "caption", text: "(this Mac)" }));
  if (loc.sync_pct != null) {
    head.append(el("span", { class: "mi" },
      el("span", { class: "caption", text: "sync " + loc.sync_pct + "%" })));
  }
  p.append(head);
  if (Array.isArray(loc.roots_summary)) {
    const labels = { claude: "Claude", antigravity: "Antigravity", codex: "Codex", pi: "Pi", zcode: "ZCode", own: "Own", learned: "Learned" };
    const strip = el("div", { class: "sk-roots" });
    for (const r of loc.roots_summary) strip.append(el("span", { class: r.exists ? "" : "caption", title: r.path,
      text: `${labels[r.root] || r.root}: ${r.skills_count}${r.exists ? "" : " (missing)"}` }));
    p.append(el("h3", { text: "5-Harness Skill Roots" }), strip);
  }
  const cnt = loc.status_counts || {};
  const chips = el("div", { class: "fchips" });
  let any = false;
  for (const k of STATUS_ORDER) {
    if (!cnt[k]) continue;
    any = true;
    chips.append(statusOf(k), el("span", { class: "caption num", text: "×" + cnt[k] }));
  }
  if (!any) chips.append(caption("no skills tracked yet"));
  p.append(chips);
  const when = loc.state_updated_at
    ? V2.fmt.rel(loc.state_updated_at) + " (" + V2.fmt.abs(loc.state_updated_at) + ")"
    : (loc.state_error || "—");
  p.append(caption("last skill-sync: " + when));
  return p;
}

function renderFleet() {
  const d = st.data;
  const c = d.central || {}, f = d.fleet || {}, loc = d.local || {}, u = d.usage || {};
  const cr = d.central_role || {};
  const fa = !!f.available;
  const reason = f.reason || "sync_status unavailable";

  if (cr.role_label) {
    body.append(el("div", { class: "health", style: "margin-bottom: 12px; display: flex; align-items: center; gap: 10px;" },
      V2.ui.status(c.ok === false ? "error" : "ok", cr.role_label),
      cr.host_url ? el("span", { class: "caption mono", text: cr.storage_role === "client" ? (cr.host_url + "/api/central/skill-resolver") : "/api/central/skill-resolver" }) : null));
  }

  if (c.ok === false) {
    body.append(el("div", { class: "unavail" },
      V2.ui.status("error", "central inventory"),
      el("div", {}, el("strong", { text: "unavailable: " }), el("span", { class: "secondary", text: c.error || "unknown error" }))));
  }

  const strip = el("div", { class: "kstrip" });
  strip.append(kpi(c.ok ? c.skills_total : null, "total skills", null,
    fa ? "every skill in the fleet (sync_status)" : "skills in the local store (inventory_get)"));
  strip.append(kpi(fa ? f.sync_pct + "%" : null, "fleet sync",
    fa ? (f.sync_pct === 100 ? "ok" : "warn") : "idle",
    fa ? "every machine holds every skill (sync_status coverage)" : reason));
  const nConf = (f.conflicted || []).length;
  strip.append(kpi(fa ? nConf : null, "conflicted", fa ? (nConf ? "error" : "ok") : "idle",
    fa ? "" : reason));
  strip.append(kpi(fa ? (f.client_ids || []).length : null, "connected machines", fa ? null : "idle",
    fa ? "" : reason));
  strip.append(kpi(loc.sync_pct == null ? null : loc.sync_pct + "%", "sync this Mac ↔ central",
    loc.sync_pct == null ? null : (loc.sync_pct === 100 ? "ok" : "warn"),
    "skills pushed by this Mac's skill-sync whose hash matches central"));
  strip.append(kpi(u.injected != null ? u.injected : null, "JIT inject (" + (u.days || 30) + " days)", null,
    (u.distinct || 0) + " distinct skills from " + (u.transcripts_scanned || 0) + " transcripts"));
  body.append(strip);

  body.append(sect("Client machines"));
  if (fa) {
    const box = el("div", { class: "tablebox" });
    body.append(box);
    tbl(box, {
      name: "skills-machines",
      columns: [
        { key: "cid", label: "Machine", mono: true },
        { key: "generation", label: "Gen", align: "num", render: (r) => (r.generation == null ? "—" : String(r.generation)) },
        { key: "skills", label: "Skills", align: "num", render: (r) => (r.skills == null ? "—" : V2.fmt.num(r.skills)) },
        { key: "missing", label: "Missing", align: "num", render: (r) => missCell(r.missing) },
        { key: "lastPush", label: "Last push", mono: true,
          render: (r) => (r.lastPush ? el("span", { text: String(r.lastPush), title: "committed_at of the newest skill this Mac pushed" })
                                     : el("span", { class: "caption", text: "—" })) },
        { key: "updated", label: "Seen", render: (r) => (r.updated ? el("span", { class: "caption", text: String(r.updated), title: "resolver updated_at (UTC)" }) : "—") },
      ],
      rows: machineRows(f),
      rowKey: (r) => r.cid,
      emptyState: { title: "No machines reported by sync_status", body: reason },
    });
    if (f.truncated) {
      body.append(caption("Showing " + (f.skills || []).length + " first rows of " + f.skills_total + " — the Missing column counts only the shown rows"));
    }
  } else {
    body.append(unavail("Other machines in the fleet", reason));
  }
  body.append(thisMacPanel(loc));

  body.append(sect("Conflicts (content differs between machines)"));
  if (!fa) body.append(unavail("conflict list", reason));
  else if (!nConf) body.append(el("div", { class: "okline" }, V2.ui.status("ok", "No skills with conflicting content between machines")));
  else {
    const rows = (f.conflicted || []).map((c2) => ({
      raw: c2,
      skill: c2.skill_id,
      decided: !!c2.decided,
      editor: (c2.latest && c2.latest.last_client_id) || "—",
      committed: (c2.latest && c2.latest.committed_at) || "—",
      machines: Object.keys(c2.hashes || {}).length,
    }));
    const box = el("div", { class: "tablebox" });
    body.append(box);
    tbl(box, {
      name: "skills-conflicts",
      columns: [
        { key: "skill", label: "Skill", mono: true },
        { key: "decided", label: "State", render: (r) => V2.ui.status(r.decided ? "ok" : "warn", r.decided ? "decided — awaiting watcher sync" : "awaiting decision") },
        { key: "editor", label: "Last edited by", mono: true },
        { key: "committed", label: "When (UTC)", mono: true },
        { key: "machines", label: "Machines", align: "num", render: (r) => String(r.machines) },
      ],
      rows,
      rowKey: (r) => r.skill,
      onOpen: (r) => openConflict(r.raw),
      rowActions: [{ label: "Details", onRun: (r) => openConflict(r.raw) }],
      emptyState: { title: "No conflicts" },
    });
    body.append(caption("read-only: this page only displays, it never resolves conflicts"));
  }

  body.append(sect("Shares received"));
  body.append(tagList(fa, f.shared_to_me, reason, (t) => (t.owner_client_id || "?") + " → " + (t.skill_id || "?")));
  body.append(sect("Recent decisions"));
  body.append(tagList(fa, f.resolutions, reason, (r) => (r.skill_id || "?") + " → " + (r.winner_client_id || "?")));

  body.append(sect("Resolve probe"));
  buildResolvePanel();

  body.append(sect("Most injected via JIT (" + (u.days || 30) + " days, from local transcripts)"));
  if (!(u.top || []).length) {
    body.append(caption("None — the prompt hook has not injected any skill in the last " + (u.days || 30) + " days"));
  } else {
    const box = el("div", { class: "tablebox" });
    body.append(box);
    const sort = sortParams("count", "desc"); // most-injected first
    const rows = applySort((u.top || []).slice(), sort.key, sort.dir, (r) => jitVal(r, sort.key));
    tbl(box, {
      name: "skills-jit",
      columns: [
        { key: "id", label: "Skill", mono: true },
        { key: "count", label: "Injects", align: "num", render: (r) => V2.fmt.num(r.count) },
        { key: "last_ts", label: "Last", render: (r) => tsCell(r.last_ts, r.last_score) },
        { key: "transcripts", label: "Transcripts", align: "num" },
      ],
      rows,
      rowKey: (r) => r.id,
      sort: sort,
      onSort: onSort,
      emptyState: { title: "None" },
    });
    body.append(caption("top " + (u.top || []).length + " of " + (u.distinct || 0) + " skills injected"));
  }

  body.append(sect("Who edited last / full-machine sync coverage"));
  if (!fa) {
    body.append(unavail("per-skill last editor & coverage",
      reason + " — see every skill in this store in the Inventory view"));
  } else {
    const q = (ctxRef.params.q || "").trim().toLowerCase();
    let rows = (f.skills || []).slice();
    if (q) rows = rows.filter((s) => s.id.toLowerCase().includes(q));
    const ids = f.client_ids || [];
    const box = el("div", { class: "tablebox" });
    body.append(box);
    const sort = sortParams(""); // default: the server's newest-committed-first order
    rows = applySort(rows, sort.key === "skill" ? "skill" : sort.key, sort.dir, (r) => covVal(r, sort.key));
    tbl(box, {
      name: "skills-coverage",
      columns: [
        { key: "skill", label: "Skill", mono: true, render: (r) => r.id },
        { key: "editor", label: "Last edited by", mono: true, render: (r) => r.last_client_id || "—" },
        { key: "committed", label: "When (UTC)", mono: true, render: (r) => r.committed_at || "—" },
        { key: "held", label: "Held by", render: (r) => {
          const held = el("span", { class: "heldlist" });
          for (const cid of ids) {
            const has = r.held_by ? r.held_by[cid] !== false : true;
            const s = V2.ui.status(has ? "ok" : "error", cid);
            s.title = cid + (has ? " — has this skill" : " — missing this skill locally");
            held.append(s);
          }
          return held;
        } },
      ],
      rows,
      rowKey: (r) => r.id,
      sort: sort,
      onSort: onSort,
      emptyState: q
        ? { title: "No skills match “" + q + "”", body: "page search filter",
            actionLabel: "Clear filters",
            onAction: () => clearFilters() }
        : { title: "fleet empty — no skills committed yet" },
    });
    if (f.truncated) body.append(caption("Showing " + rows.length + " first rows of " + f.skills_total));
  }
}

/** chips of "owner → skill" strings; renders the unavailable note when the fleet is down. */
function tagList(available, items, reason, fmt) {
  if (!available) return unavail("fleet data", reason);
  const wrap = el("div", { class: "taglist" });
  if (!(items || []).length) return caption("None");
  for (const it of items) wrap.append(el("span", { class: "tag mono", text: fmt(it) }));
  return wrap;
}

function openConflict(c) {
  const dl = el("dl", { class: "kv" });
  kvRow(dl, "Skill", el("span", { class: "mono", text: c.skill_id }));
  kvRow(dl, "State", V2.ui.status(c.decided ? "ok" : "warn", c.decided ? "decided — awaiting watcher sync" : "awaiting decision"));
  const lt = c.latest || {};
  kvRow(dl, "Last edited by", el("span", { class: "mono", text: lt.last_client_id || "?" }));
  kvRow(dl, "When", el("span", { class: "mono", text: lt.committed_at || "?" }));
  if (c.winner && c.winner.client_id) {
    kvRow(dl, "Winning version", el("span", { class: "mono", text: c.winner.client_id }));
  }
  const rows = Object.entries(c.hashes || {}).map(([cid, sha]) => el("tr", {},
    el("td", {}, cid),
    el("td", {}, el("span", { class: "mono", text: String(sha).slice(0, 10) + "…", title: String(sha) })),
    el("td", {}, el("span", { class: "mono", text: String((c.edited_at || {})[cid] || "—") }))));
  const content = el("div", {},
    dl,
    el("h3", { class: "drawer-sub", text: "content hash per machine" }),
    el("table", { class: "mini" },
      el("thead", {}, el("tr", {}, el("th", { text: "Machines" }), el("th", { text: "content hash" }), el("th", { text: "Edited when" }))),
      el("tbody", {}, rows)),
    caption("read-only: this page only displays, it never resolves conflicts"));
  V2.ui.drawer({ title: "Conflict · " + c.skill_id, content: content });
}

/* ── resolve probe (read-only ranking query; POST keeps the text out of URLs/logs) ── */

function buildResolvePanel() {
  const p = el("div", { class: "panel" });
  const form = el("form", { class: "fbar" });
  const input = el("input", { type: "text", maxlength: "500", autocomplete: "off",
    placeholder: "Type a sample prompt, e.g. “render a unity prefab to png”", "aria-label": "Resolve query" });
  input.value = st.resolve ? st.resolve.q : "";
  const sel = el("select", { "aria-label": "Result limit" });
  for (const n of [3, 5, 10]) sel.append(el("option", { value: String(n), text: "top " + n }));
  sel.value = st.resolve && st.resolve.limit ? st.resolve.limit : "5";
  const btn = el("button", { class: "btn primary sm", type: "submit", text: "Resolve" });
  form.append(input, sel, btn);
  const out = el("div", { class: "resolve-out" });
  p.append(form, out, caption(
    "Uses the same resolver as the prompt hook: Jev picks a single skill or none; if Jev is down it falls back to embedding " +
    "(inject when score ≥ " + INJECT_MIN_FALLBACK + ")"));
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    runResolve(input, sel, out);
  });
  body.append(p);
  if (st.resolve) out.append(resolveOutNode());
}

async function runResolve(input, sel, out) {
  const q = input.value.trim();
  if (!q) {
    st.resolve = null;
    out.textContent = "";
    out.append(el("p", { class: "caption", text: "Type a query first" }));
    return;
  }
  st.resolve = { q: q, limit: sel.value, loading: true };
  out.textContent = "";
  out.append(V2.ui.status("running", "ranking…"));
  try {
    const r = await V2.api.post("/api/svc/skills/resolve", { query: q, limit: Number(sel.value) });
    if (r.status !== "ok") throw new Error(r.message || "resolve failed");
    st.resolve = { q: q, limit: sel.value, r: r };
  } catch (e) {
    st.resolve = { q: q, limit: sel.value, error: e.message };
  }
  out.textContent = "";
  out.append(resolveOutNode());
}

function resolveOutNode() {
  const rs = st.resolve;
  if (!rs) return null;
  if (rs.loading) return V2.ui.status("running", "ranking…");
  if (rs.error) {
    return el("div", { class: "unavail" },
      V2.ui.status("error", "resolve failed"),
      el("div", { class: "secondary", text: rs.error }));
  }
  const d = rs.r;
  const thr = typeof d.inject_threshold === "number" ? d.inject_threshold : INJECT_MIN_FALLBACK;
  const via = (d.selector === "jev_choice" ? "Jev choice" : "embedding")
    + (d.jev_fallback ? " (Jev fallback: " + d.jev_fallback + ")" : "");
  const box = el("div", {});
  box.append(el("p", { class: "caption", text:
    (d.shortlist || []).length + " results · " + V2.fmt.dur((d.elapsed_ms || 0) / 1000) +
    " · selected by " + via + " · inject threshold " + thr }));
  if (!(d.shortlist || []).length) {
    box.append(el("p", { class: "caption", text: "None — no skill matches the query" }));
    return box;
  }
  const max = Math.max(1, ...(d.shortlist || []).map((s) => s.score || 0));
  const list = el("div", { class: "rhits" });
  (d.shortlist || []).forEach((s, i) => {
    const decided = s.selector === "jev_choice";
    const injects = i === 0 && (decided || (s.score || 0) >= thr);
    const row = el("div", { class: "rhit" },
      el("span", { class: "rank num", text: String(i + 1) }),
      el("span", { class: "name mono", text: s.id, title: s.description && s.description !== s.id ? s.description : null }));
    const bar = el("span", { class: "bar", "aria-hidden": "true" });
    bar.append(el("span", { class: (s.score || 0) >= thr ? "hi" : "",
      style: "width:" + Math.max(2, Math.round(100 * (s.score || 0) / max)) + "%" }));
    row.append(bar);
    row.append(el("span", { class: "score num", text: s.score == null ? "—" : s.score.toFixed(3) }));
    if (injects) row.append(V2.ui.status("ok", "will be injected"));
    list.append(row);
  });
  box.append(list);
  return box;
}

/* ── shared sort plumbing (sort key/direction live in the URL) ──────────────── */

function sortParams(defaultKey, defaultDir) {
  const d = ctxRef.params.dir || defaultDir || "asc";
  return { key: ctxRef.params.sort || defaultKey || "", dir: d === "desc" ? "desc" : "asc" };
}

function onSort(key, dir) {
  ctxRef.setParams({ sort: key, dir: dir === "asc" ? "" : dir }, { replace: true });
  render();
}

function jitVal(r, key) {
  if (key === "id") return r.id.toLowerCase();
  if (key === "count") return r.count || 0;
  if (key === "last_ts") return r.last_ts || 0;
  if (key === "transcripts") return r.transcripts || 0;
  return "";
}

function covVal(r, key) {
  if (key === "skill") return r.id.toLowerCase();
  if (key === "editor") return r.last_client_id || "";
  if (key === "committed") return r.committed_at || "";
  return "";
}

function clearFilters() {
  ctxRef.setParams({ q: "", status: "" }, { replace: true });
  const input = document.getElementById("page-search");
  if (input) input.value = "";
  render();
}

/* ══ INVENTORY VIEW ══════════════════════════════════════════════════════════ */

function invVal(r, key) {
  switch (key) {
    case "id": return r.id.toLowerCase();
    case "source": return r.local_root || "~"; // sorts last
    case "status": return STATE_RANK[(STATUS_INFO[r.local_status] || {}).state] != null
      ? STATE_RANK[(STATUS_INFO[r.local_status] || {}).state] : 9;
    case "sha": return r.sha256 || "";
    case "injects": return r.jit_count || 0;
    case "last": return r.jit_last_ts || 0;
  }
  return "";
}

function renderInventory() {
  const d = st.data;

  const cp = el("div", { class: "panel" });
  const meta = el("div", { class: "metarow" });
  meta.append(metaItem("identity", d.client_id, true));
  meta.append(metaItem("generation", String(d.generation == null ? "—" : d.generation)));
  meta.append(metaItem("skills", V2.fmt.num(d.skills_total)));
  meta.append(metaItem("read", V2.fmt.rel(d.fetched_at), false, V2.fmt.abs(d.fetched_at)));
  const chat = V2.ui.status("idle", "chat integration unavailable");
  chat.title = "central exposes no chat-health check, so no status is reported";
  meta.append(chat);
  cp.append(meta);
  cp.append(caption("This tab is read-only: share grant / revoke, conflict resolve and forget are not offered in Mission Control"));
  body.append(cp);

  const counts = {};
  for (const s of d.skills || []) counts[s.local_status] = (counts[s.local_status] || 0) + 1;
  body.append(sect("Status compared to this Mac"));
  const cur = ctxRef.params.status || "";
  const chips = el("div", { class: "fchips", role: "group", "aria-label": "Filter by sync status" });
  const mkChip = (key, label, n, title) => {
    const active = (key || "") === cur;
    const b = el("button", { class: "fchip", type: "button", "aria-pressed": String(active), text: label },
      el("span", { class: "n num", text: String(n) }));
    if (title) b.title = title;
    if (!n && !active) b.disabled = true;
    b.addEventListener("click", () => {
      ctxRef.setParams({ status: active ? "" : key }, { replace: true });
      render();
    });
    return b;
  };
  chips.append(mkChip("", "All", (d.skills || []).length, ""));
  for (const k of STATUS_ORDER) {
    chips.append(mkChip(k, STATUS_INFO[k].word, counts[k] || 0,
      STATUS_INFO[k].tip + (counts[k] ? " (" + counts[k] + ")" : "")));
  }
  body.append(chips);

  const q = (ctxRef.params.q || "").trim().toLowerCase();
  const statusF = ctxRef.params.status || "";
  let rows = (d.skills || []).slice();
  if (q) rows = rows.filter((s) => s.id.toLowerCase().includes(q));
  if (statusF) rows = rows.filter((s) => s.local_status === statusF);
  const sort = sortParams("id");
  rows = applySort(rows, sort.key, sort.dir, (r) => invVal(r, sort.key));

  body.append(sect("Central skill inventory",
    el("span", { class: "caption num", text: rows.length + " / " + (d.skills || []).length })));
  const box = el("div", { class: "tablebox" });
  body.append(box);
  const filtered = Boolean(q || statusF);
  tbl(box, {
    name: "skills-inventory",
    columns: [
      { key: "id", label: "Skill", mono: true,
        render: (r) => el("span", { text: r.id, title: r.name && r.name !== r.id ? r.name : null }) },
      { key: "source", label: "Source",
        render: (r) => (r.local_root ? el("span", { text: r.local_root, title: "SKILL.md root on this Mac" })
                                      : el("span", { class: "caption", text: "—", title: "this skill's SKILL.md is not on this Mac" })) },
      { key: "status", label: "Status", render: (r) => statusOf(r.local_status) },
      { key: "sha", label: "SHA-256", mono: true,
        render: (r) => (r.sha256 ? el("span", { text: r.sha256.slice(0, 12) + "…", title: r.sha256 }) : "—") },
      { key: "injects", label: "Injects 30 d", align: "num", render: (r) => V2.fmt.num(r.jit_count || 0) },
      { key: "last", label: "Last inject", render: (r) => tsCell(r.jit_last_ts, r.jit_last_score) },
    ],
    rows,
    rowKey: (r) => r.id,
    sort,
    onSort,
    onOpen: openSkill,
    rowActions: [{ label: "Details", onRun: openSkill }],
    emptyState: filtered
      ? { title: "No skills match the current filters",
          body: [q ? "search: “" + q + "”" : "", statusF ? "status: " + (STATUS_INFO[statusF] || {}).word : ""]
            .filter(Boolean).join(" · "),
          actionLabel: "Clear filters", onAction: clearFilters }
      : { title: "No skills in the central inventory",
          body: "skill-sync pushes this Mac's SKILL.md files to the resolver (session start / turn end) " +
                "and /santaclaude:learn adds auto-learned ones — they appear here after the first push.",
          actionLabel: "Reload", onAction: () => { firstLoad = true; load().catch(() => {}); } },
  });

  const localOnly = d.local_only || [];
  if (localOnly.length) {
    const byRoot = {};
    for (const r of localOnly) (byRoot[r.root] = byRoot[r.root] || []).push(r.id);
    const p = el("div", { class: "panel" });
    p.append(el("h2", { class: "panel-title", text: "Local SKILL.md files not in central (" + localOnly.length + ")" }));
    p.append(caption("Not in the central store yet: awaiting the next skill-sync round (session start / turn end) or a failed push"));
    for (const root of Object.keys(byRoot)) {
      p.append(el("p", { class: "secondary" },
        el("strong", { text: root + " (" + byRoot[root].length + "): " }),
        el("span", { class: "mono", text: byRoot[root].join("  ") })));
    }
    body.append(p);
  }
}

function openSkill(r) {
  const info = STATUS_INFO[r.local_status] || { state: "idle", word: r.local_status, tip: "" };
  const dl = el("dl", { class: "kv" });
  kvRow(dl, "Skill", el("span", { class: "mono", text: r.id }));
  if (r.name && r.name !== r.id) kvRow(dl, "Name", r.name);
  const stCell = el("span", {});
  stCell.append(statusOf(r.local_status));
  if (info.tip) stCell.append(el("div", { class: "caption", text: info.tip }));
  kvRow(dl, "Status", stCell);
  kvRow(dl, "Source root", r.local_root
    ? el("span", { text: r.local_root })
    : el("span", { class: "caption", text: "— no SKILL.md found on this Mac" }));
  if (r.sha256) {
    const row = el("span", { class: "sharow" },
      el("span", { class: "sha mono", text: r.sha256 }));
    row.append(el("button", { class: "btn sm", type: "button", text: "Copy",
      onclick: () => copyText(r.sha256, "SHA-256 copied") }));
    kvRow(dl, "SHA-256", row);
  }
  kvRow(dl, "Injects (30 d)", el("span", { class: "num", text: V2.fmt.num(r.jit_count || 0) }));
  kvRow(dl, "Last inject", r.jit_last_ts
    ? el("span", { text: V2.fmt.rel(r.jit_last_ts), title: V2.fmt.abs(r.jit_last_ts) })
    : el("span", { class: "caption", text: "never" }));
  if (r.jit_last_score != null) {
    kvRow(dl, "Last score", el("span", { class: "num mono", text: String(r.jit_last_score) }));
  }
  const content = el("div", {},
    dl,
    caption("Read-only view — edit the local SKILL.md and skill-sync will push it in the next round"));
  const seq = ++detailSeq;
  const preview = caption("Loading local SKILL.md…");
  content.append(preview);
  V2.ui.drawer({ title: "Skill · " + r.id, content, onClose: () => { if (detailSeq === seq) detailSeq++; } });
  V2.api.get("/api/svc/skills/detail", { id: r.id }).catch(() => null).then((d) => {
    if (detailSeq !== seq) return;
    if (!d?.local_found) {
      preview.textContent = d ? "No local SKILL.md found." : "Local preview unavailable.";
      return;
    }
    preview.remove();
    kvRow(dl, "Local path", el("span", {}, el("code", { text: d.path }), " ",
      el("button", { type: "button", class: "btn sm", text: "Copy path", onclick: () => copyText(d.path, "Path copied") })));
    if (d.companions?.length) content.append(el("h3", { text: "Companion files" }), el("ul", {},
      ...d.companions.map((f) => el("li", { class: "mono", text: typeof f === "string" ? f : f.rel_path || f.path || f.name }))));
    content.append(el("h3", { text: "SKILL.md" + (d.truncated ? " (truncated)" : "") }),
      el("pre", { class: "sk-preview", text: d.content }));
  });
}

})();

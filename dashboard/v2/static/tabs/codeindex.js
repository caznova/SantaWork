/* Tab type: operational — code index service status (DESIGN.md §1).
 *
 * Parity with dashboard/static/svc-codeindex.js + svc-codeindex.css + dashboard/svc_codeindex.py,
 * rebuilt on the V2 API: upstream health, built-in folder watchers, projects × worktrees table
 * (status, files/symbols, last indexed, lag reasons), per-row detail drawer, search_code
 * playground, LSP backend status, and confirmed destructive index removal.
 *
 * URL state: ?p=<project>/<worktree> (search + LSP selection), ?mode, ?sq (playground query);
 * the page search ("q") filters the projects table.
 *
 * Helpers implemented locally (not part of the V2 API): el() DOM builder, health/watcher
 * chip rows, lag-reason derivation, playground result list, kv drawer rows.
 */
(function () {
"use strict";

const POLL_MS = 15000; // server caches the overview ~10 s (svc_codeindex.CACHE_TTL)
const MODES = ["structural", "semantic", "hybrid", "auto"];
const STATE_RANK = { error: 0, warn: 1, ok: 2, idle: 3 };

const st = {
  data: null,   // last good overview payload
  raw: "",
  haveData: false,
  search: null, // { p, mode, sq, loading? } | { p, mode, sq, data, ms } | { p, mode, sq, error }
  lsp: null,    // { p, loading? } | { p, data } | { p, error }
  deleteState: new Map(),
  selected: new Set(),
  deleting: false,
};

let body = null;
let ctxRef = null;
let firstLoad = true;
let searchTimer = null;
let searchSeq = 0, lspSeq = 0;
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

function caption(text, title) {
  return el("p", { class: "caption", text: text, title: title || null });
}

function latencyLabel(ms) {
  if (ms == null) return "";
  return ms < 1000 ? Math.round(ms) + " ms" : V2.fmt.dur(ms / 1000);
}

function kvRow(dl, label, valueNode) {
  dl.append(el("dt", { text: label }));
  const dd = el("dd");
  if (valueNode) dd.append(valueNode);
  dl.append(dd);
  return dd;
}

function rowKey(p) { return p.project_id + "/" + p.worktree_id; }
function splitKey(key) {
  const i = key.lastIndexOf("/");
  return i < 0 ? [key, "main"] : [key.slice(0, i), key.slice(i + 1)];
}
function deleteProgress(p) { return st.deleteState.get(rowKey(p)); }
function deleteUncertain(p) { const state = deleteProgress(p); return Boolean(state && state.uncertain); }
function watcherStatus(w) {
  const paused = w.enabled === false || st.data?.watcher_settings?.enabled === false;
  const word = paused ? "paused" : w.status || "unknown";
  return { state: word === "ready" ? "ok" : word === "error" ? "error" : "warn",
    word, title: w.last_error || w.path };
}
function indexing(p) { return p.pending_generation != null || p.state === "indexing" || p.state === "building"; }
function deleteDisabledReason(p) {
  if (!p) return "The index is no longer listed. Refresh the selection.";
  if (deleteUncertain(p)) return "Delete may still be completing on the server; refresh to check its status before trying again.";
  if (indexing(p)) return "Indexing is in progress; wait for it to finish before deleting.";
  return null;
}
function needsTypedId(p) { return Boolean(p.watcher) || Number(p.symbols || 0) > 10000; }
function uncertainDeleteError(e) { return e.status === 0 || e.status === 408 || e.status === 502 || e.status === 504; }
function unverifiedMessage(label) {
  return "Could not verify watcher " + label + " — it may re-register this project";
}
function refreshAfterUncertainDelete() {
  firstLoad = false;
  load(true).then(() => {
    for (const [key, state] of st.deleteState) {
      if (state.uncertain && st.data.projects.some((p) => rowKey(p) === key)) st.deleteState.delete(key);
    }
    render();
  }).catch(() => {});
}

/** Row status: ready / building-or-other state / error / never indexed. */
function rowStatus(p) {
  if (p.error) return { state: "error", word: "error", title: p.error };
  if (p.state === "ready") return { state: "ok", word: "ready", title: "ready generation " + (p.ready_generation || "—") };
  if (p.state) return { state: "warn", word: String(p.state), title: "state: " + p.state };
  return { state: "idle", word: "unindexed", title: "project registered, no index pass yet" };
}

/** Lag/freshness: the first reason that makes this row not "up to date". */
function freshness(p) {
  if (p.error) return { state: "error", word: "status failed", title: p.error };
  if (!p.state) return { state: "idle", word: "never indexed", title: "no index_status state reported yet" };
  if (p.state === "empty") return { state: "idle", word: "nothing indexed", title: "the index holds no files yet — the first indexing pass fills it" };
  if (p.pending_generation) {
    return { state: "warn", word: "building gen " + p.pending_generation,
             title: "generation " + p.pending_generation + " is indexing; ready generation is " + (p.ready_generation || "—") };
  }
  if (p.semantic_matches_structural === false) {
    return { state: "warn", word: "semantic behind",
             title: "semantic embeddings do not match the structural index yet" };
  }
  return p.watcher ? watcherStatus(p.watcher) :
    { state: "warn", word: "no watcher", title: "Add a watched folder to keep this index updated." };
}

function statusCell(p) {
  return statusBadge(rowStatus(p));
}

function statusBadge(s) {
  const e = V2.ui.status(s.state, s.word);
  if (s.title) e.title = s.title;
  return e;
}

function freshCell(p) {
  return statusBadge(freshness(p));
}

function lastCell(p) {
  if (!p.published) return el("span", { class: "caption", text: "—" });
  const t = [V2.fmt.abs(p.published)];
  if (p.seq != null) t.push("seq " + p.seq);
  return el("span", { text: V2.fmt.rel(p.published), title: t.join(" · ") });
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

function sortParams(defaultKey, defaultDir) {
  const d = ctxRef.params.dir || defaultDir || "asc";
  return { key: ctxRef.params.sort || defaultKey || "", dir: d === "desc" ? "desc" : "asc" };
}

function onSort(key, dir) {
  ctxRef.setParams({ sort: key, dir: dir === "asc" ? "" : dir }, { replace: true });
  render();
}

function ciSortVal(r, key) {
  switch (key) {
    case "index": return rowKey(r).toLowerCase();
    case "status": return STATE_RANK[rowStatus(r).state] != null ? STATE_RANK[rowStatus(r).state] : 9;
    case "files": return r.files || 0;
    case "symbols": return r.symbols || 0;
    case "last": return r.published || 0;
    case "fresh": return STATE_RANK[freshness(r).state] != null ? STATE_RANK[freshness(r).state] : 9;
  }
  return "";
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

/* Local table builder mirrors V2.ui.table while keeping selection stable through redraws. */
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
  const bulk = el("div", { class: "v2-bulk", hidden: "" });
  const barRight = el("div", {});
  const densityBtn = el("button", { class: "btn ghost sm", text: densityLabel(density()) + " ▾" });
  densityBtn.addEventListener("click", () => {
    V2.ui.menu(densityBtn, ["compact", "regular", "relaxed"].map((d) => ({
      label: densityLabel(d),
      checked: d === density(),
      onSelect() { try { localStorage.setItem(storeKey, d); } catch { /* in-memory only */ } render(); },
    })));
  });
  barRight.append(densityBtn);
  bar.append(bulk, barRight);
  const wrap = el("div", { class: "v2-table-wrap" });
  const table = el("table", { class: "v2-table", "data-density": density() });
  const thead = el("thead");
  const tbody = el("tbody");
  table.append(thead, tbody);
  wrap.append(table);
  host.append(bar, wrap);

  const hrow = el("tr");
  if (o.selectable) {
    const headCheck = el("input", { type: "checkbox", "aria-label": "Select all visible indexes" });
    headCheck.addEventListener("change", () => {
      if (headCheck.checked) o.rows.forEach((r) => st.selected.add(keyOf(r)));
      else o.rows.forEach((r) => st.selected.delete(keyOf(r)));
      render();
    });
    hrow.append(el("th", { class: "col-check" }, headCheck));
    headCheck.checked = o.rows.length > 0 && o.rows.every((r) => st.selected.has(keyOf(r)));
    headCheck.indeterminate = !headCheck.checked && o.rows.some((r) => st.selected.has(keyOf(r)));
  }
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
      btn.addEventListener("click", () => o.onSort(col.key, sorted && o.sort.dir === "asc" ? "desc" : "asc"));
      th.append(btn);
    } else th.append(el("span", { text: col.label }));
    hrow.append(th);
  }
  if (o.rowActions && o.rowActions.length) {
    hrow.append(el("th", { class: "col-actions" }, el("span", { class: "sr-only", text: "Row actions" })));
  }
  thead.append(hrow);
  const rowByKey = new Map();
  o.rows.forEach((row, i) => {
    const key = keyOf(row, i);
    rowByKey.set(key, row);
    const tr = el("tr", { tabindex: "0", "data-key": key });
    if (st.selected.has(key)) tr.setAttribute("aria-selected", "true");
    if (o.selectable) {
      const cb = el("input", { type: "checkbox", "aria-label": "Select index " + key });
      cb.checked = st.selected.has(key);
      cb.addEventListener("change", () => { if (cb.checked) st.selected.add(key); else st.selected.delete(key); render(); });
      tr.append(el("td", { class: "col-check" }, cb));
    }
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
        const disabled = act.disabled && act.disabled(row);
        const button = el("button", {
          class: "row-action" + (act.danger ? " danger" : ""),
          "aria-label": act.label + " — row " + key,
          title: disabled ? act.disabledReason(row) : null,
          "aria-disabled": disabled ? "true" : null,
          onclick: (ev) => { ev.stopPropagation(); if (!disabled) act.onRun(row); },
          text: act.label,
        });
        if (disabled) { button.disabled = true; button.setAttribute("aria-describedby", "delete-disabled-" + safeId(key)); }
        holder.append(button);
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
      if (idx >= 0 && o.onOpen) { ev.preventDefault(); o.onOpen(rowByKey.get(rows[idx].dataset.key)); }
      return;
    }
    ev.preventDefault();
    const next = ev.key === "j" ? Math.min(rows.length - 1, idx + 1) : Math.max(0, (idx < 0 ? 0 : idx - 1));
    rows[next].focus();
    rows[next].scrollIntoView({ block: "nearest" });
  });
  const showSelectAll = Boolean(o.selectable && o.showSelectAllMatching && o.filteredCount > 0);
  if (o.selectable && (st.selected.size || showSelectAll)) {
    bulk.hidden = false;
    if (st.selected.size) {
      bulk.append(el("span", { class: "v2-bulk-count", text: V2.fmt.num(st.selected.size) + " selected" }));
      bulk.append(el("button", { class: "btn sm danger", text: "Delete " + st.selected.size + " indexes", onclick: () => confirmDelete(selectedRows()) }));
      bulk.append(el("button", { class: "btn ghost sm", text: "Clear selection", onclick: () => { st.selected.clear(); render(); } }));
    }
    if (showSelectAll) {
      bulk.append(el("button", { class: "btn ghost sm", text: "Select all " + o.filteredCount + " matching", onclick: () => { st.selected.clear(); o.allFilteredRows.forEach((r) => st.selected.add(keyOf(r))); render(); } }));
    }
  }
}

function safeId(value) { return String(value).replace(/[^a-zA-Z0-9_-]/g, "-"); }
function selectedRows() {
  return ((st.data && st.data.projects) || []).filter((p) => st.selected.has(rowKey(p)));
}

/* ── registration ──────────────────────────────────────────────────────────── */

V2.register({
  id: "codeindex",
  title: "Code index",
  group: "Knowledge",
  keys: "x",
  purpose: "Which project indexes are fresh, which watcher is behind, and whether search answers.",
  mount(host, ctx) {
    ctxRef = ctx;
    firstLoad = true;
    body = el("section", { class: "t-codeindex" });
    host.append(body);

    ctx.actions.textContent = "";
    const refresh = el("button", { class: "btn sm", type: "button", text: "Refresh" });
    refresh.addEventListener("click", () => { firstLoad = false; load(true).catch(() => {}); });
    ctx.actions.append(refresh, purgeButton());

    const input = document.getElementById("page-search");
    const onSearch = () => {
      clearTimeout(searchTimer);
      // the shell writes ctx.params.q ~250 ms after input; re-render after that lands
      searchTimer = setTimeout(() => { if (st.data) render(); }, 350);
    };
    input.addEventListener("input", onSearch);
    cleanup.push(() => input.removeEventListener("input", onSearch));
    ctx.poll(() => load(false), POLL_MS);
  },
  unmount() {
    searchSeq++;
    lspSeq++;
    clearTimeout(searchTimer);
    while (cleanup.length) cleanup.pop()();
    body = null;
    ctxRef = null;
    st.data = null;
    st.raw = "";
    st.search = null;
    st.lsp = null;
    st.haveData = false;
    st.selected.clear();
    st.deleteState.clear();
    st.deleting = false;
    firstLoad = true;
  },
  navMeta(shared) {
    // Service status shape from /api/status services.code_index.
    return Promise.resolve(shared ? shared.status : V2.api.get("/api/status")).then((s) => {
      const raw = s.services && s.services.code_index;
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

/* ── loading ───────────────────────────────────────────────────────────────── */

async function load(fresh) {
  const sk = firstLoad ? skeleton(body, 6) : null;
  try {
    const data = await V2.api.get("/api/svc/codeindex/overview", fresh ? { fresh: "1" } : null);
    const raw = JSON.stringify(data);
    firstLoad = false;
    if (sk) sk.cancel();
    if (raw !== st.raw || !st.haveData) {
      st.data = data;
      st.raw = raw;
      st.haveData = true;
      const current = new Set((data.projects || []).map(rowKey));
      for (const key of st.selected) if (!current.has(key)) st.selected.delete(key);
      for (const key of st.deleteState.keys()) if (!current.has(key)) st.deleteState.delete(key);
      render();
    }
    ctxRef.setFreshness((data && data.checked_at) || Date.now() / 1000);
  } catch (e) {
    firstLoad = false;
    if (sk) sk.cancel();
    if (!st.haveData && body) {
      body.textContent = "";
      errBox(body, { what: "Couldn't load code index status", why: e.message,
        onRetry: () => { firstLoad = true; load(false).catch(() => {}); } });
    }
    throw e;
  }
}

/* ── render ────────────────────────────────────────────────────────────────── */

function render() {
  if (!body || !st.data) return;
  const d = st.data;
  body.textContent = "";

  // upstream health line — its failure does not blank the rest of the page
  const u = d.upstream || {};
  const health = el("div", { class: "health" });
  const statusLabel = u.ok
    ? ("online" + (u.role_label ? (" · " + u.role_label) : ""))
    : ("down" + (u.role_label ? (" · " + u.role_label) : ""));
  health.append(V2.ui.status(u.ok ? "ok" : "error", statusLabel));
  if (u.ok) {
    health.append(el("span", { class: "url", text: u.url || "" }));
    health.append(caption([latencyLabel(u.latency_ms), u.transport || ""].filter(Boolean).join(" · ")));
  } else {
    health.append(el("span", { class: "url", text: u.url || "" }));
    health.append(el("span", { class: "secondary", text: u.error || "health check failed" }));
  }
  body.append(health);

  body.append(sect("Built-in Folder Watchers",
    el("a", { href: "#/settings", text: "Auto-Add Settings" })),
    el("button", { class: "btn sm", text: "+ Add Watched Folder", onclick: addWatchedFolder }));
  if (!d.watchers_error) renderWatchers(d.watchers || []);
  else {
    body.append(el("div", { class: "unavail" },
      V2.ui.status("error", "Watchers unavailable"),
      el("div", { class: "secondary", text: d.watchers_error })));
  }

  body.append(sect("Projects × worktrees",
    d.projects && d.projects.length ? el("span", { class: "caption num", text:
      (d.projects || []).filter((p) => p.state === "ready").length + " ready / " + d.projects.length }) : null));
  if (d.list_error) {
    body.append(el("div", { class: "unavail" },
      V2.ui.status("error", "list_projects failed"),
      el("div", { class: "secondary", text: d.list_error })));
  }
  renderProjectsTable();

  body.append(sect("Search playground", "search_code, read-only"));
  renderSearchPanel();

  body.append(sect("LSP", "backends per project"));
  renderLspPanel();
}

function sect(title, note) {
  const w = el("div", { class: "sect" }, el("h2", { class: "sect-title", text: title }));
  if (note) w.append(typeof note === "string" ? el("span", { class: "caption", text: note }) : note);
  return w;
}

function addWatchedFolder() {
  const ctx = ctxRef;
  const form = el("form", { class: "fbar" });
  const pathInput = el("input", { type: "text", required: "", placeholder: "/path/to/project" });
  const add = el("button", { class: "btn primary", type: "submit", text: "Add folder" });
  form.append(el("label", {}, "Folder path on this SantaWork host ", pathInput), add);
  const drawer = V2.ui.drawer({ title: "Add Watched Folder", content: form });
  pathInput.focus();
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const path = pathInput.value.trim();
    if (add.disabled) return;
    if (!path) {
      pathInput.value = "";
      pathInput.reportValidity();
      return;
    }
    add.disabled = true;
    add.textContent = "Adding…";
    try {
      const { result } = await V2.api.post("/api/svc/codeindex/watch_add", { path });
      if (ctx !== ctxRef) return;
      drawer.close();
      const error = result.folder?.last_error;
      ctx.toast(error ? "Folder added, indexing failed: " + error : "Folder added", { kind: error ? "warn" : "ok" });
      await load(true);
    } catch (e) {
      if (ctx === ctxRef) ctx.toast(e.message, { kind: "error" });
    } finally {
      add.disabled = false;
      add.textContent = "Add folder";
    }
  });
}

async function updateWatcher(action, { project_id }) {
  const ctx = ctxRef;
  if (action === "remove" && !await ctx.confirm({ title: "Stop watching " + project_id + "?",
    body: "The existing index will be kept.", confirmLabel: "Stop watching", cancelLabel: "Cancel" })) return;
  if (ctx !== ctxRef) return;
  try {
    if (action === "sync") ctx.toast("Syncing " + project_id + "…", { kind: "info" });
    const url = action === "sync" ? "/api/svc/codeindex/watch_sync" : "/api/svc/codeindex/watch_remove";
    const { result } = await V2.api.post(url, { project_id });
    if (ctx !== ctxRef) return;
    const error = result.error || result.results?.[0]?.error || (action === "sync" && !result.results?.length && "Folder no longer watched");
    const done = action === "sync" ? "Folder synced" : "Stopped watching folder";
    ctx.toast(error || done, { kind: error ? "error" : "ok" });
    await load(true);
  } catch (e) {
    if (ctx === ctxRef) ctx.toast(e.message, { kind: "error" });
  }
}

function renderWatchers(rows) {
  const box = el("div", { class: "tablebox" });
  body.append(box);
  tbl(box, {
    name: "codeindex-watchers", rows, rowKey: (w) => w.path,
    columns: [
      { key: "project_id", label: "Project" },
      { key: "path", label: "Folder", mono: true },
      { key: "status", label: "Status", render: (w) => statusBadge(watcherStatus(w)) },
      { key: "added_by", label: "Added by" },
      { key: "files_indexed", label: "Files", align: "num", render: (w) => V2.fmt.num(w.files_indexed ?? 0) },
      { key: "last_synced_at", label: "Last sync", render: (w) => w.last_synced_at ? V2.fmt.rel(w.last_synced_at) : "Never" },
    ],
    rowActions: [
      { label: "Sync now", onRun: (w) => updateWatcher("sync", w) },
      { label: "Remove", onRun: (w) => updateWatcher("remove", w) },
    ],
    emptyState: { title: "No watched folders", body: "Add a folder or enable Auto-Add in Settings to keep indexes current." },
  });
}

function renderProjectsTable() {
  const d = st.data;
  const q = (ctxRef.params.q || "").trim().toLowerCase();
  const allFilteredRows = (d.projects || []).filter((p) => !q || rowKey(p).toLowerCase().includes(q));
  let rows = allFilteredRows.slice();
  const sort = sortParams("");
  rows = applySort(rows, sort.key, sort.dir, (r) => ciSortVal(r, sort.key));

  const box = el("div", { class: "tablebox" });
  body.append(box);
  const anyProjects = (d.projects || []).length > 0;
  tbl(box, {
    name: "codeindex-projects",
    columns: [
      { key: "index", label: "Index", mono: true, render: (p) => el("span", { text: rowKey(p) }) },
      { key: "status", label: "Status", render: statusCell },
      { key: "files", label: "Files", align: "num", render: (p) => (p.files == null ? "—" : V2.fmt.num(p.files)) },
      { key: "symbols", label: "Symbols", align: "num", render: (p) => (p.symbols == null ? "—" : V2.fmt.num(p.symbols)) },
      { key: "last", label: "Last indexed", render: lastCell },
      { key: "fresh", label: "Freshness", render: freshCell },
      { key: "delete-state", label: "Delete status", render: renderDeleteStatus },
    ],
    rows,
    allFilteredRows,
    filteredCount: allFilteredRows.length,
    showSelectAllMatching: Boolean(q),
    selectable: true,
    rowKey,
    sort,
    onSort,
    onOpen: openDetails,
    rowActions: [
      { label: "Search", onRun: (p) => jumpToSearch(p) },
      { label: "Details", onRun: openDetails },
      { label: "Delete index…", danger: true, disabled: deleteDisabledReason, disabledReason: deleteDisabledReason,
        onRun: (p) => confirmDelete([p]) },
    ],
    emptyState: !anyProjects
      ? { title: "No indexed projects yet",
          body: "Add a watched folder above. The project appears after the first indexing pass.",
          actionLabel: "Reload", onAction: () => { firstLoad = true; load(false).catch(() => {}); } }
      : (q ? { title: "No projects match “" + q + "”", body: "page search filter",
               actionLabel: "Clear filters", onAction: clearFilters }
           : { title: "No projects" }),
  });
  if (q) box.append(caption(rows.length + " / " + d.projects.length + " showing (filter: “" + q + "”)"));
  for (const p of rows) {
    if (indexing(p) && !deleteProgress(p)) {
      const button = Array.from(box.querySelectorAll(".row-action")).find((candidate) =>
        candidate.getAttribute("aria-label") === "Delete index… — row " + rowKey(p));
      if (button) button.insertAdjacentElement("afterend", el("span", {
        class: "delete-disabled-reason caption", id: "delete-disabled-" + safeId(rowKey(p)),
        text: "Indexing is in progress; deletion is unavailable.",
      }));
    }
  }
}

function renderDeleteStatus(p) {
  const state = deleteProgress(p);
  if (!state) return el("span", { class: "caption", text: "—" });
  const out = el("span", { class: "delete-status", role: state.status === "failed" ? "alert" : "status" });
  out.append(el("span", { text: state.status === "deleting" ? "deleting…" : state.status === "deleted" ? "deleted" : "failed" }));
  if (state.message) out.append(el("span", { class: "delete-message", text: state.message }));
  (state.unverifiedWatchers || []).forEach((label) => out.append(el("span", {
    class: "delete-message", text: unverifiedMessage(label),
  })));
  if (state.status === "failed") out.append(el("button", {
    class: "btn ghost sm",
    text: state.uncertain ? "Refresh" : "Retry",
    onclick: state.uncertain ? refreshAfterUncertainDelete : () => confirmDelete([p]),
  }));
  return out;
}

function clearFilters() {
  ctxRef.setParams({ q: "" }, { replace: true });
  const input = document.getElementById("page-search");
  if (input) input.value = "";
  render();
}

async function confirmDelete(projects) {
  if (st.deleting || !projects || !projects.length) return;
  const ctx = ctxRef;
  const currentRow = (key) => st.data?.projects?.find((row) => rowKey(row) === key);
  const keys = [...new Set(projects.map(rowKey))];
  const allowed = (key) => {
    const reason = deleteDisabledReason(currentRow(key));
    if (!reason) return true;
    ctx.toast("Cannot delete " + key + ": " + reason, { kind: "warn" });
    return false;
  };
  if (!keys.every(allowed)) return;
  if (!await showDeleteDialog(keys.map(currentRow)) || ctx !== ctxRef || st.deleting) return;
  st.deleting = true;
  let failed = 0, deleted = 0;
  const unverified = [];
  try {
    for (const key of keys) {
      if (ctx !== ctxRef) return;
      // Polls can change eligibility while the dialog or another DELETE is pending.
      if (!allowed(key)) { failed++; continue; }
      const [project_id, worktree_id] = splitKey(key);
      const watcher = currentRow(key).watcher;
      st.deleteState.set(key, { status: "deleting" });
      render();
      try {
        const result = await V2.api.post("/api/svc/codeindex/delete_project", {
          project_id, worktree_id, confirm: project_id + "/" + worktree_id,
        });
        if (ctx !== ctxRef) return;
        const unverifiedWatchers = watcher && !result.watcher?.removed ? [watcher.path] : [];
        st.deleteState.set(key, { status: "deleted", unverifiedWatchers });
        st.selected.delete(key);
        deleted++;
        unverified.push(...unverifiedWatchers);
      } catch (e) {
        if (ctx !== ctxRef) return;
        const uncertain = uncertainDeleteError(e);
        st.deleteState.set(key, {
          status: "failed",
          message: uncertain
            ? "The delete may still be completing on the server. Refresh to check its status before trying again."
            : e.message,
          uncertain,
        });
        failed++;
      }
      render();
    }
  } finally {
    if (ctx === ctxRef) st.deleting = false;
  }
  const resultMessage = "Deleted " + deleted + " indexes" + (failed ? " · " + failed + " failed" : "");
  ctxRef.toast(unverified.length ? resultMessage + " · " + unverified.map(unverifiedMessage).join(" · ") : resultMessage,
    { kind: failed || unverified.length ? "error" : "ok" });
  await load(true).catch(() => {});
}

function showDeleteDialog(unique) {
  return new Promise((resolve) => {
    const modal = el("div", { class: "delete-dialog", role: "dialog", "aria-modal": "true" });
    const title = el("h2", { class: "delete-title", text: unique.length === 1 ? "Delete code index?" : "Delete code indexes?" });
    title.id = "delete-title";
    modal.setAttribute("aria-labelledby", title.id);
    modal.append(title);
    modal.append(el("p", { class: "delete-warning", text:
      "This irreversibly drops the vectors and mirror for each listed index. They can only be rebuilt by re-indexing from source. There is no Undo." }));
    const list = el("ul", { class: "delete-list" });
    unique.forEach((p) => {
      const item = el("li", {},
        el("strong", { class: "mono", text: rowKey(p) }),
        el("span", { text: V2.fmt.num(p.files || 0) + " files · " + V2.fmt.num(p.symbols || 0) + " symbols" }));
      if (p.watcher) {
        item.append(el("span", { class: "watcher-warning", text: "Also stops watching " + p.watcher.path }));
      }
      list.append(item);
    });
    modal.append(list);
    let typed = null, required = "";
    const highRisk = unique.filter(needsTypedId);
    if (highRisk.length) {
      required = unique.length === 1 ? unique[0].project_id : highRisk.map((p) => p.project_id).join(", ");
      modal.append(el("p", { class: "typed-warning", text:
        "Type the project id " + required + " to continue; an active watcher or more than 10,000 symbols makes this a high-impact deletion." }));
      typed = el("input", { type: "text", autocomplete: "off", class: "delete-typed", "aria-label": "Type project id " + required });
      modal.append(typed);
    }
    const actions = el("div", { class: "delete-actions" });
    const keep = el("button", { class: "btn", text: "Keep", onclick: () => finish(false) });
    const confirm = el("button", {
      class: "btn danger",
      text: unique.length === 1 ? "Delete " + rowKey(unique[0]) : "Delete " + unique.length + " indexes",
      disabled: typed ? "" : null,
      onclick: () => finish(true),
    });
    actions.append(keep, confirm);
    modal.append(actions);
    if (typed) typed.addEventListener("input", () => { confirm.disabled = typed.value !== required; });
    const backdrop = el("div", { class: "overlay-backdrop" }, modal);
    const prev = document.activeElement;
    function finish(value) {
      document.removeEventListener("keydown", onKey, true);
      backdrop.remove();
      if (prev && prev.focus) prev.focus();
      resolve(value);
    }
    function onKey(ev) {
      if (ev.key === "Escape") { ev.stopPropagation(); finish(false); }
      else if (ev.key === "Tab") {
        const focusables = Array.from(modal.querySelectorAll('button:not([disabled]), input'));
        if (!focusables.length) return;
        if (ev.shiftKey && document.activeElement === focusables[0]) { ev.preventDefault(); focusables[focusables.length - 1].focus(); }
        else if (!ev.shiftKey && document.activeElement === focusables[focusables.length - 1]) { ev.preventDefault(); focusables[0].focus(); }
      }
    }
    backdrop.addEventListener("mousedown", (ev) => { if (ev.target === backdrop) finish(false); });
    document.getElementById("overlays").append(backdrop);
    document.addEventListener("keydown", onKey, true);
    (typed || keep).focus();
  });
}

/* ── drawer: full index_status projection for one row ──────────────────────── */

function purgeButton(project) {
  const button = el("button", { class: "btn sm ci-purge", type: "button", text: "Purge stale" });
  button.addEventListener("click", async () => {
    if (button.disabled) return;
    const ctx = ctxRef, mount = body;
    const scope = project ? { project_id: project.project_id, worktree_id: project.worktree_id } : {};
    const request = (dry_run) => V2.api.post("/api/svc/codeindex/purge_stale", { dry_run, ...scope });
    const refusals = (result) => result.projects.filter((p) => p.status === "refused")
      .map((p) => `${p.collection || p.project_id}: ${p.reason || "refused"}`).join("; ");
    button.disabled = true;
    try {
      const preview = await request(true);
      if (mount !== body) return;
      const refused = refusals(preview);
      if (!preview.total_stale_points) {
        ctx.toast(refused ? "Purge refused: " + refused : "No stale generations to purge", { kind: refused ? "warn" : "ok" });
        return;
      }
      const collections = preview.projects.filter((p) => p.status === "dry_run" && Object.keys(p.stale || {}).length).map((p) => p.collection);
      const message = `${preview.total_stale_points} stale points in ${collections.join(", ")}.` + (refused ? " Refused: " + refused : "");
      if (!await ctx.confirm({ title: "Purge stale generations?", message, body: message, confirmLabel: "Purge stale points", danger: true }) || mount !== body) return;
      const result = await request(false);
      if (mount !== body) return;
      const skipped = refusals(result);
      ctx.toast(`Deleted ${result.total_deleted_points} stale points` + (skipped ? ". Refused: " + skipped : ""), { kind: skipped ? "warn" : "ok" });
      await load(true);
    } catch (e) {
      if (mount === body) ctx.toast("Could not purge stale generations: " + e.message, { kind: "error" });
    } finally { button.disabled = false; }
  });
  return button;
}

function openDetails(p) {
  const dl = el("dl", { class: "kv" });
  kvRow(dl, "Index", el("span", { class: "mono", text: rowKey(p) }));
  kvRow(dl, "Status", statusCell(p));
  kvRow(dl, "Freshness", freshCell(p));
  kvRow(dl, "Ready gen", el("span", { class: "mono", text: p.ready_generation == null ? "—" : String(p.ready_generation) }));
  if (p.pending_generation != null) {
    kvRow(dl, "Pending gen", el("span", { class: "mono", text: String(p.pending_generation) }));
  }
  kvRow(dl, "Branch @ commit", el("span", { class: "mono", text: (p.branch || "—") + " @ " + (p.base_commit || "—") }));
  if (p.published) {
    kvRow(dl, "Published", el("span", { text: V2.fmt.abs(p.published) + " · " + V2.fmt.rel(p.published) +
      (p.seq != null ? " · seq " + p.seq : "") }));
  }
  if (p.source_instance) kvRow(dl, "From instance", p.source_instance);
  kvRow(dl, "Files / symbols / edges", el("span", { class: "num", text:
    (p.files == null ? "—" : V2.fmt.num(p.files)) + " / " +
    (p.symbols == null ? "—" : V2.fmt.num(p.symbols)) + " / " +
    (p.edges == null ? "—" : V2.fmt.num(p.edges)) }));
  kvRow(dl, "Semantic = structural",
    p.semantic_matches_structural == null ? el("span", { class: "caption", text: "—" })
      : V2.ui.status(p.semantic_matches_structural ? "ok" : "warn", String(p.semantic_matches_structural)));
  if (p.embedding) {
    kvRow(dl, "Embedding", el("span", { text: (p.embedding.status || "—") +
      (p.embedding.points != null ? " · " + V2.fmt.num(p.embedding.points) + " points" : "") }));
  }
  if ((p.supported_modes || []).length) kvRow(dl, "Modes", p.supported_modes.join(", "));
  const caps = Object.entries(p.caps || {}).map(([k, v]) => k + ":" + v);
  if (caps.length) kvRow(dl, "Capabilities", el("span", { class: "mono", text: caps.join("  ") }));
  const w = p.watcher;
  if (w) {
    const s = watcherStatus(w);
    kvRow(dl, "Watcher", V2.ui.status(s.state, w.path + " · " + s.word));
  } else {
    kvRow(dl, "Watcher", el("span", { class: "caption", text: "not watched" }));
  }
  if (p.last_error) {
    kvRow(dl, "Last error", el("span", { class: "errtext", text:
      typeof p.last_error === "string" ? p.last_error : JSON.stringify(p.last_error) }));
  }
  if (p.error) kvRow(dl, "index_status error", el("span", { class: "errtext", text: p.error }));
  const content = el("div", {}, dl,
    caption("Purge only stale generations for " + rowKey(p) + ". Reindex through the watcher."), purgeButton(p));
  V2.ui.drawer({ title: "Index · " + rowKey(p), content: content });
}

/* ── search playground ─────────────────────────────────────────────────────── */

function searchableProjects() {
  return ((st.data && st.data.projects) || []).filter((p) => !p.error);
}

function selectValue() {
  const keys = searchableProjects().map(rowKey);
  const cur = ctxRef.params.p;
  if (cur && keys.includes(cur)) return cur;
  const ready = searchableProjects().filter((p) => p.state === "ready").map(rowKey);
  return ready[0] || keys[0] || "";
}

function cssEscape(v) {
  return (window.CSS && CSS.escape) ? CSS.escape(v) : v.replace(/"/g, '\\"');
}

function renderSearchPanel() {
  const p = el("div", { class: "panel" });
  const form = el("form", { class: "fbar" });
  const sel = el("select", { "aria-label": "Project to search" });
  const val = selectValue();
  for (const proj of searchableProjects()) sel.append(el("option", { value: rowKey(proj), text: rowKey(proj) }));
  sel.value = val;
  sel.addEventListener("change", () => {
    ctxRef.setParams({ p: sel.value }, { replace: true });
    loadLsp(sel.value);
  });
  const q = el("input", { type: "search", autocomplete: "off", class: "grow",
    placeholder: "query (symbol, path or natural language)", "aria-label": "Search query" });
  q.value = ctxRef.params.sq || "";
  const mode = el("select", { "aria-label": "Search mode" });
  for (const m of MODES) mode.append(el("option", { value: m, text: m }));
  mode.value = MODES.includes(ctxRef.params.mode) ? ctxRef.params.mode : "structural";
  const btn = el("button", { class: "btn primary sm", type: "submit", text: "search_code" });
  const meta = el("span", { class: "meta caption" });
  form.append(sel, q, mode, btn, meta);
  const out = el("div", { class: "search-out" });
  p.append(form, out);
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    submitSearch(sel.value, q.value.trim(), mode.value, meta, out);
  });
  body.append(p);
  if (st.search) {
    sel.value = st.search.p && sel.querySelector('option[value="' + cssEscape(st.search.p) + '"]') ? st.search.p : val;
    mode.value = st.search.mode;
    q.value = st.search.sq;
    renderSearchOut(out, meta);
  } else {
    meta.textContent = "pick a project and enter a query";
  }
  if (val && !st.lsp) loadLsp(val);
}

async function submitSearch(key, query, mode, meta, out) {
  const seq = ++searchSeq;
  if (!key || !query) {
    st.search = null;
    out.textContent = "";
    meta.textContent = !key ? "pick a project" : "enter a query";
    return;
  }
  const [pid, wt] = splitKey(key);
  ctxRef.setParams({ p: key, mode: mode, sq: query }, { replace: true });
  st.search = { p: key, mode: mode, sq: query, loading: true };
  meta.textContent = "";
  out.textContent = "";
  out.append(V2.ui.status("running", "searching…"));
  const t0 = performance.now();
  try {
    const d = await V2.api.get("/api/svc/codeindex/search",
      { project_id: pid, worktree_id: wt, q: query, mode: mode, limit: 20 });
    if (seq !== searchSeq) return;
    st.search = { p: key, mode: mode, sq: query, data: d, ms: Math.round(performance.now() - t0) };
  } catch (e) {
    if (seq !== searchSeq) return;
    st.search = { p: key, mode: mode, sq: query, error: e.message };
  }
  // An overview refresh may have rebuilt the playground during the request.
  out = body.querySelector(".search-out");
  meta = body.querySelector(".fbar .meta");
  if (out) {
    out.textContent = "";
    renderSearchOut(out, meta);
  }
}

function renderSearchOut(out, meta) {
  const s = st.search;
  if (!s) return;
  if (s.loading) { out.append(V2.ui.status("running", "searching…")); return; }
  if (s.error) {
    out.append(el("div", { class: "unavail" },
      V2.ui.status("error", "search failed"),
      el("div", { class: "secondary", text: s.error })));
    return;
  }
  const d = s.data;
  if (meta) {
    meta.textContent = (d.results || []).length + " result(s) · mode " + (d.mode_used || d.mode_requested) +
      " · gen " + (d.generation || "-") + " · " + V2.fmt.dur((s.ms || 0) / 1000);
  }
  if (!(d.results || []).length) {
    emptyBox(out, {
      title: "No results",
      body: "“" + d.query + "” found nothing in " + d.project_id + "/" + d.worktree_id +
        " (mode " + (d.mode_used || d.mode_requested) + "). Try mode semantic for natural-language queries.",
    });
    return;
  }
  for (const r of d.results) {
    const loc = r.path + ":" + r.line + (r.end_line && r.end_line !== r.line ? "-" + r.end_line : "");
    const hit = el("div", { class: "hit" },
      el("div", { class: "hitline" },
        el("span", { class: "loc mono", text: loc, title: "gen " + (d.generation || "-") + " · branch " + (d.branch || "-") }),
        r.name ? el("strong", { text: r.name }) : null,
        el("span", { class: "hitmeta", text: [r.kind || r.match, r.score != null ? "score " + r.score : "", r.source]
          .filter(Boolean).join(" · ") })),
      r.snippet ? el("pre", { class: "snip", text: r.snippet }) : null);
    out.append(hit);
  }
}

function jumpToSearch(p) {
  const key = rowKey(p);
  ctxRef.setParams({ p: key }, { replace: true });
  render();
  const input = body.querySelector('.fbar input[type="search"]');
  if (input) {
    input.focus();
    input.scrollIntoView({ block: "nearest" });
  }
}

/* ── LSP backends ──────────────────────────────────────────────────────────── */

function renderLspPanel() {
  const p = el("div", { class: "panel" });
  const form = el("div", { class: "fbar" });
  const sel = el("select", { "aria-label": "Project for LSP status" });
  const val = selectValue();
  for (const proj of searchableProjects()) sel.append(el("option", { value: rowKey(proj), text: rowKey(proj) }));
  sel.value = st.lsp && st.lsp.p && sel.querySelector('option[value="' + cssEscape(st.lsp.p) + '"]') ? st.lsp.p : val;
  const btn = el("button", { class: "btn sm", type: "button", text: "Refresh LSP" });
  const meta = el("span", { class: "lsp-meta caption" });
  btn.addEventListener("click", () => loadLsp(sel.value));
  sel.addEventListener("change", () => { ctxRef.setParams({ p: sel.value }, { replace: true }); loadLsp(sel.value); });
  form.append(sel, btn, meta);
  const out = el("div", { class: "lsp-out" });
  p.append(form, out);
  body.append(p);
  if (st.lsp) renderLspOut();
}

async function loadLsp(key) {
  const seq = ++lspSeq;
  if (!key) { st.lsp = null; renderLspOut(); return; }
  st.lsp = { p: key, loading: true };
  renderLspOut();
  const [pid, wt] = splitKey(key);
  try {
    const d = await V2.api.get("/api/svc/codeindex/lsp", { project_id: pid, worktree_id: wt });
    if (seq !== lspSeq) return;
    st.lsp = { p: key, data: d };
  } catch (e) {
    if (seq !== lspSeq) return;
    st.lsp = { p: key, error: e.message };
  }
  renderLspOut();
}

function renderLspOut() {
  const out = body && body.querySelector(".lsp-out");
  const meta = body && body.querySelector(".lsp-meta");
  if (!out) return;
  const s = st.lsp;
  out.textContent = "";
  if (meta) meta.textContent = "";
  if (!s) return;
  if (s.loading) { out.append(V2.ui.status("running", "loading…")); return; }
  if (s.error) {
    out.append(el("div", { class: "unavail" },
      V2.ui.status("error", "lsp_status failed"),
      el("div", { class: "secondary", text: s.error })));
    return;
  }
  const d = s.data;
  const backends = Object.entries(d.backends || {});
  if (!backends.length) {
    out.append(caption("no LSP backends reported"));
    return;
  }
  const row = el("div", { class: "watchers" });
  for (const [name, v] of backends) {
    const chip = V2.ui.status(v.installed ? "ok" : "error", name + (v.installed ? " installed" : " missing"));
    chip.title = [v.version, v.build_context].filter(Boolean).join(" · ") || name;
    if (v.version || v.build_context) {
      chip.append(el("span", { class: "caption", text: [v.version, v.build_context].filter(Boolean).join(" · ") }));
    }
    row.append(chip);
  }
  out.append(row);
  out.append(caption("lifecycle: " + (d.lifecycle || "—") + " · generation " + (d.generation || "—")));
}

})();

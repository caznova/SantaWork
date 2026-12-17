/* SantaWork dashboard v2 — app shell.
 *
 * Exposes the V2 API every tab builds on (contract: dashboard/v2/DESIGN.md §5):
 *
 *   V2.register({ id, title, group, purpose, keys, mount(el, ctx), unmount(), navMeta() })
 *   ctx   = { id, params, setParams(obj, {replace}), setFreshness(ts|null, {stale}), poll(fn, ms),
 *             toast(msg, {undo, kind}), confirm(opts) -> Promise<bool>, announce(text),
 *             actions (Element for page-header buttons), root (the tab's container element) }
 *   V2.api.get(path, query) / V2.api.post(path, body) / V2.api.send(method, path, body)
 *   V2.ui.status(state, label) · skeleton(el, rows, kind) · empty(el, opts) · error(el, opts)
 *   V2.ui.table(el, opts) · chips(el, filters, onRemove, onClearAll) · drawer(opts) · menu(anchor, items)
 *   V2.fmt.rel(ts) abs(ts) dur(seconds) num(n) bytes(n) · V2.esc(text)
 *
 * A tab file calls V2.register() at load time (all scripts load before the router boots on
 * DOMContentLoaded) and renders only into the element it is handed. Tabs never touch another
 * tab's DOM; view state (filters, selection, range) lives in the hash query via ctx.setParams.
 */
(function () {
"use strict";

/* ── tiny helpers ──────────────────────────────────────────────────────────── */

/** Escape a string for interpolation into HTML. Anything not built by V2.ui.* goes through this. */
function esc(text) {
  return String(text == null ? "" : text).replace(/[&<>"']/g, function (c) {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
  });
}

/** DOM builder: el("div", {class: "row", onclick: fn}, child, …) — children may be strings (escaped? no: text). */
function el(tag, attrs) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const k of Object.keys(attrs)) {
      const v = attrs[k];
      if (v == null) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "html") node.innerHTML = v; // only ever called with escaped/constant markup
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

/** localStorage guarded: private browsing / cleared site data must never break the shell. */
const store = {
  mem: {},
  get(key) { try { return localStorage.getItem(key) ?? this.mem[key] ?? null; } catch { return this.mem[key] ?? null; } },
  set(key, val) { this.mem[key] = val; try { localStorage.setItem(key, val); } catch { /* in-memory only */ } },
};

const THEME_KEY = "santa.v2.theme";
const THEMES = ["auto", "light", "dark"];

function applyTheme() {
  const t = store.get(THEME_KEY) || "auto";
  if (t === "auto") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.setAttribute("data-theme", t);
  const label = t.charAt(0).toUpperCase() + t.slice(1);
  for (const id of ["theme-btn", "drawer-theme-btn"]) {
    const btn = document.getElementById(id);
    if (btn) {
      btn.textContent = id === "drawer-theme-btn" ? "Theme: " + label : label;
      btn.setAttribute("aria-label", "Colour theme: " + t + " — activate to switch");
    }
  }
}

function cycleTheme() {
  const cur = store.get(THEME_KEY) || "auto";
  const next = THEMES[(THEMES.indexOf(cur) + 1) % THEMES.length];
  store.set(THEME_KEY, next);
  applyTheme();
  announce("Theme: " + next);
}

/* ── format helpers ────────────────────────────────────────────────────────── */

const fmt = {
  /** Relative time: "just now", "42 s ago", "3 min ago", "2 h ago", "3 d ago"; beyond that absolute. */
  rel(ts) {
    if (!ts) return "—";
    const s = Math.max(0, (Date.now() / 1000) - ts);
    if (s < 10) return "just now";
    if (s < 60) return Math.round(s) + " s ago";
    if (s < 3600) { const m = Math.round(s / 60); return m + " min ago"; }
    if (s < 86400) { const h = Math.round(s / 3600); return h + " h ago"; }
    if (s < 7 * 86400) { const d = Math.round(s / 86400); return d + " d ago"; }
    return fmt.abs(ts);
  },
  /** Absolute local time: "14:03:22" today, "2026-10-14 14:03" otherwise. */
  abs(ts) {
    if (!ts) return "—";
    const d = new Date(ts * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    const time = pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
    const sameDay = new Date().toDateString() === d.toDateString();
    return sameDay ? time
      : d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " + time.slice(0, 5);
  },
  /** Duration from seconds: "0.2 s", "1.2 s", "42 s", "4 min 10 s", "2 h 05 m". */
  dur(seconds) {
    if (seconds == null || isNaN(seconds)) return "—";
    const s = Number(seconds);
    if (s < 1) return s.toFixed(1) + " s";
    if (s < 10) return s.toFixed(1) + " s";
    if (s < 60) return Math.round(s) + " s";
    if (s < 3600) return Math.floor(s / 60) + " min " + Math.round(s % 60) + " s";
    const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
    return h + " h " + String(m).padStart(2, "0") + " m";
  },
  /** Thousands separators: 12431 → "12,431". */
  num(n) {
    if (n == null || isNaN(n)) return "—";
    return Number(n).toLocaleString("en-US");
  },
  /** Byte sizes: 1536 → "1.5 KB". */
  bytes(n) {
    if (n == null || isNaN(n)) return "—";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let v = Number(n), i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return (i === 0 ? v : v.toFixed(1)) + " " + units[i];
  },
};

/* ── V2 API object (filled in below) ───────────────────────────────────────── */

const V2 = { esc, fmt, version: "3.0" };
window.V2 = V2;

/* ── tab registry ──────────────────────────────────────────────────────────── */

const registry = new Map(); // id -> spec, in registration order

/**
 * Register a tab. Call once at script load time.
 * @param {Object} spec
 * @param {string} spec.id Route id, also the hash: #/<id>.
 * @param {string} spec.title Page title (<h1>, document.title, nav label).
 * @param {string} spec.group Sidebar group, sentence case ("Now", "Work", "Config", "Knowledge").
 * @param {string} spec.purpose One line shown under the h1: what this page decides.
 * @param {string} [spec.keys] Jump key after "g" (e.g. "o").
 * @param {(el: HTMLElement, ctx: Object) => void} spec.mount Render the page into el.
 * @param {() => void} [spec.unmount] Stop timers/listeners; ctx.poll handles clean up for you.
 * @param {(shared: Object) => Promise<{text?: string, state?: string}>} [spec.navMeta] Sidebar meta.
 */
V2.register = function (spec) {
  if (!spec || !spec.id || typeof spec.mount !== "function") {
    throw new Error("V2.register needs { id, mount }");
  }
  registry.set(spec.id, spec);
};

V2.tabs = function () { return Array.from(registry.values()); };
V2.tab = function (id) { return registry.get(id) || null; };

/* ── API client (JSON over the same-origin /api proxy, mesh-node aware) ────── */

const MESH_PATH_MATCH = String((typeof location !== "undefined" && location.pathname) || "")
  .match(/^\/mesh-node\/([A-Za-z0-9._-]+)(?:\/|$)/);
const MESH_VIEW_NODE = MESH_PATH_MATCH ? MESH_PATH_MATCH[1] : null;
const MESH_PREFIX = MESH_VIEW_NODE ? ("/mesh-node/" + MESH_VIEW_NODE) : "";

V2.meshViewNode = MESH_VIEW_NODE;
V2.gatewayNodeId = null;
V2.meshNodes = [];

V2.apiUrl = function apiUrl(path) {
  const s = String(path || "");
  if (!MESH_PREFIX || !s.startsWith("/") || s.startsWith(MESH_PREFIX + "/")) return s;
  return MESH_PREFIX + s;
};

V2.switchMeshNode = function switchMeshNode(nodeId, gatewayNodeId) {
  const gw = gatewayNodeId || V2.gatewayNodeId;
  const hash = (typeof location !== "undefined" && location.hash) ? location.hash : "#/overview";
  const target = (!nodeId || (gw && nodeId === gw))
    ? ("/" + hash)
    : ("/mesh-node/" + encodeURIComponent(nodeId) + "/" + hash);
  try {
    window.webkit?.messageHandlers?.santaworkNode?.postMessage(String(nodeId || ""));
  } catch { /* browser mode */ }
  if (typeof location !== "undefined") location.href = target;
};


/**
 * Send one API call. Throws Error(message) carrying the server's own message;
 * err.status is the HTTP status, err.data the parsed body when JSON.
 * @param {string} method
 * @param {string} path "/api/…" — proxied by serve_v2 to the dashboard backend.
 * @param {Object|Array|null} [body] JSON-serialised when present.
 * @returns {Promise<Object|Array|null>} parsed JSON body
 */
V2.api = {
  async send(method, path, body) {
    const opts = { method, headers: {} };
    if (body !== undefined && body !== null) {
      opts.body = JSON.stringify(body);
      opts.headers["Content-Type"] = "application/json";
    }
    let resp;
    try {
      resp = await fetch(V2.apiUrl(path), opts);
    } catch (e) {
      throw httpError("Dashboard server unreachable — is serve_v2 running?", 0, null);
    }
    const text = await resp.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { data = null; }
    if (!resp.ok) {
      const msg = (data && (data.message || data.error)) || "Request failed (HTTP " + resp.status + ")";
      throw httpError(msg, resp.status, data);
    }
    return data;
  },
  /** GET with an optional query object ({limit: 5} → ?limit=5). */
  get(path, query) {
    return V2.api.send("GET", path + qs(query));
  },
  /** POST a JSON body. */
  post(path, body) {
    return V2.api.send("POST", path, body);
  },
};

function qs(query, sorted = false) {
  if (!query) return "";
  const p = new URLSearchParams();
  const keys = Object.keys(query);
  for (const k of sorted ? keys.sort() : keys) {
    if (query[k] !== undefined && query[k] !== null) p.set(k, query[k]);
  }
  const s = p.toString();
  return s ? "?" + s : "";
}

function httpError(message, status, data) {
  const e = new Error(message);
  e.status = status;
  e.data = data;
  return e;
}

/* ── ui: status / skeleton / empty / error ─────────────────────────────────── */

const GLYPHS = { ok: "●", warn: "▲", error: "■", idle: "○", running: "◐" };

/**
 * Status = colour + shape + word, never colour alone.
 * @param {"ok"|"warn"|"error"|"idle"|"running"} state
 * @param {string} [label] defaults to the state word.
 * @returns {HTMLElement} span.v2-status
 */
/** Copy text: native app bridge, Clipboard API, execCommand, then the dashboard host's clipboard. */
V2.copyText = async function copyText(text) {
  const s = String(text);
  const bridge = window.webkit?.messageHandlers?.santaworkClipboard;
  if (bridge) {
    bridge.postMessage(s);
    return true;
  }
  try {
    await navigator.clipboard.writeText(s);
    return true;
  } catch (_) { /* insecure context / denied: try the next way */ }
  const ta = document.createElement("textarea");
  ta.value = s;
  ta.setAttribute("readonly", "");
  ta.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0";
  document.body.append(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
  ta.remove();
  if (ok) return true;
  const res = await V2.api.post("/api/app/clipboard", { text: s });
  if (!res || !res.copied) throw new Error("Copy failed: clipboard unavailable");
  return true;
};

V2.ui = {};

V2.ui.fullName = function (node, fullText) {
  if (!node || !fullText) return node;
  node.setAttribute("data-full-name", fullText);
  node.setAttribute("title", fullText);
  return node;
};

V2.ui.status = function (state, label) {
  const span = el("span", { class: "v2-status", "data-state": state || "idle" });
  span.append(el("span", { class: "glyph", "aria-hidden": "true", text: GLYPHS[state] || GLYPHS.idle }));
  span.append(el("span", { text: label || state || "unknown" }));
  return span;
};

/**
 * Skeleton that mirrors the real layout. Shows NOTHING for < 300 ms (fast loads must not
 * flicker), then renders placeholder rows. Call handle.cancel() when real data lands —
 * whether or not the skeleton became visible.
 * @param {HTMLElement} host container (gets aria-busy while showing)
 * @param {number} [rows=5] how many placeholder rows/lines
 * @param {"table"|"cards"|"text"} [kind="table"]
 * @returns {{ cancel: function(): void }}
 */
V2.ui.skeleton = function (host, rows, kind) {
  const n = Math.max(1, rows || 5);
  const state = { timer: null, box: null, el: host };
  state.timer = setTimeout(function () {
    const box = el("div", { class: "v2-skeleton", "aria-hidden": "true" });
    if (kind === "cards") {
      for (let i = 0; i < Math.min(n, 9); i++) {
        const card = el("div", { class: "sk-line" });
        card.style.height = "72px";
        card.style.width = "100%";
        box.append(card);
      }
    } else if (kind === "text") {
      for (let i = 0; i < n; i++) box.append(el("div", { class: "sk-line", style: "width:" + (96 - i * 9) + "%" }));
    } else {
      box.append(el("div", { class: "sk-head" }));
      for (let i = 0; i < n; i++) box.append(el("div", { class: "sk-line" }));
    }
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
};

/**
 * Empty state — never a blank panel.
 * @param {HTMLElement} host container
 * @param {Object} o
 * @param {string} o.title what this panel is ("No running workers")
 * @param {string} [o.body] what will appear here / which filter caused it
 * @param {string} [o.actionLabel] the ONE action that fills it ("Clear filters")
 * @param {function} [o.onAction]
 * @returns {HTMLElement} the box (already appended)
 */
V2.ui.empty = function (host, o) {
  const box = el("div", { class: "v2-empty", role: "status" },
    el("div", { class: "v2-empty-title", text: (o && o.title) || "Nothing here yet" }));
  if (o && o.body) box.append(el("p", { class: "v2-empty-body", text: o.body }));
  if (o && o.actionLabel && o.onAction) {
    box.append(el("button", { class: "btn", onclick: o.onAction, text: o.actionLabel }));
  }
  host.append(box);
  return box;
};

/**
 * Error state: what failed + why (the server's own message) + Retry. role="alert".
 * @param {HTMLElement} host container
 * @param {Object} o
 * @param {string} o.what plain words: "Couldn't load worker cards"
 * @param {string} [o.why] server message / cause
 * @param {function} [o.onRetry]
 * @returns {HTMLElement} the box (already appended)
 */
V2.ui.error = function (host, o) {
  const box = el("div", { class: "v2-error", role: "alert" });
  box.append(V2.ui.status("error", "Error"));
  box.append(el("div", { class: "v2-error-title", text: (o && o.what) || "Something failed" }));
  if (o && o.why) box.append(el("p", { class: "v2-error-why", text: o.why }));
  if (o && o.onRetry) box.append(el("button", { class: "btn", onclick: o.onRetry, text: "Retry" }));
  host.append(box);
  return box;
};

/* ── ui: filter chips ──────────────────────────────────────────────────────── */

/**
 * Active-filter chips with per-chip remove and "Clear all".
 * @param {HTMLElement} host container (cleared each call)
 * @param {Array<{key: string, label: string}>} filters
 * @param {function(string)} onRemove called with the removed filter's key
 * @param {function} [onClearAll]
 * @returns {HTMLElement} container
 */
V2.ui.chips = function (host, filters, onRemove, onClearAll) {
  host.textContent = "";
  const list = filters || [];
  if (!list.length) return host;
  for (const f of list) {
    const chip = el("span", { class: "v2-chip" }, f.label);
    chip.append(el("button", {
      class: "v2-chip-x", "aria-label": "Remove filter " + f.label,
      onclick: () => onRemove && onRemove(f.key),
      html: "&times;",
    }));
    host.append(chip);
  }
  if (onClearAll) host.append(el("button", { class: "btn ghost sm clear-all", onclick: onClearAll, text: "Clear all" }));
  return host;
};

/* ── ui: table ─────────────────────────────────────────────────────────────── */

/**
 * Data table with sticky header, persisted density, sortable columns, row selection with
 * a bulk bar that appears only when something is selected, hover-revealed row actions and
 * j/k keyboard row navigation. Re-render by calling V2.ui.table(host, opts) again (selection
 * and density survive via the opts.name storage key); the returned handle offers
 * .update({rows}) to swap rows in place and .destroy().
 *
 * @param {HTMLElement} host container (cleared each call)
 * @param {Object} opts
 * @param {string} [opts.name] storage key part for density (default: host.id or "default")
 * @param {Array<{key: string, label: string, align?: "left"|"right"|"num", mono?: boolean,
 *                width?: string, render?: (row, ctxRow) => (string|Node)}>} opts.columns
 * @param {Array<Object>} opts.rows
 * @param {(row: Object) => string} [opts.rowKey] stable row key (default row.id ?? index)
 * @param {"compact"|"regular"|"relaxed"} [opts.density] default until the user toggles
 * @param {{key: string, dir: "asc"|"desc"}} [opts.sort]
 * @param {function(key: string, dir: string)} [opts.onSort] called with the NEXT direction
 * @param {boolean} [opts.selectable] add a checkbox column
 * @param {function(rows: Array<Object>)} [opts.onSelect] called on every selection change
 * @param {Array<{label: string, danger?: boolean, onRun: (rows: Array<Object>) => void}>} [opts.bulkActions]
 * @param {Array<{label: string, danger?: boolean, onRun: (row: Object) => void}>} [opts.rowActions]
 * @param {{title: string, body?: string, actionLabel?: string, onAction?: function}} [opts.emptyState]
 * @param {function(row: Object)} [opts.onOpen] Enter on a focused row
 * @returns {{ update: function(Object): void, destroy: function(): void, selected: function(): Array<Object> }}
 */
V2.ui.table = function (host, opts) {
  const o = opts || {};
  const storeKey = "santa.v2.density." + (o.name || host.id || "default");
  const density = store.get(storeKey) || o.density || "regular";
  const columns = o.columns || [];
  const keyOf = o.rowKey || ((row, i) => String(row.id != null ? row.id : i));
  const selected = new Set();
  const state = {}; // headCheck ref lives here; syncSelection needs it

  host.textContent = "";
  if (!o.rows || !o.rows.length) {
    const es = o.emptyState || { title: "No rows" };
    V2.ui.empty(host, es);
    return { update() {}, destroy() {}, selected: () => [] };
  }

  const bar = el("div", { class: "v2-tablebar" });
  const bulk = el("div", { class: "v2-bulk", hidden: "" });
  const barRight = el("div", {});
  bar.append(bulk, barRight);

  const densityBtn = el("button", { class: "btn ghost sm", text: densityLabel(density) + " ▾" });
  densityBtn.addEventListener("click", () => {
    V2.ui.menu(densityBtn, ["compact", "regular", "relaxed"].map((d) => ({
      label: densityLabel(d),
      checked: d === currentDensity(),
      onSelect() { store.set(storeKey, d); rerender(); },
    })));
  });
  barRight.append(densityBtn);

  const wrap = el("div", { class: "v2-table-wrap" });
  const table = el("table", { class: "v2-table", "data-density": currentDensity() });
  const thead = el("thead");
  const tbody = el("tbody");
  table.append(thead, tbody);
  wrap.append(table);
  host.append(bar, wrap);

  function currentDensity() { return store.get(storeKey) || o.density || "regular"; }
  function densityLabel(d) { return d.charAt(0).toUpperCase() + d.slice(1); }

  function rerender() { V2.ui.table(host, opts); }

  // header row
  const hrow = el("tr");
  if (o.selectable) {
    const headCheck = el("input", { type: "checkbox", "aria-label": "Select all rows" });
    headCheck.addEventListener("change", () => {
      const rows = o.rows;
      if (headCheck.checked) rows.forEach((r) => selected.add(keyOf(r)));
      else selected.clear();
      syncSelection();
    });
    hrow.append(el("th", { class: "col-check" }, headCheck));
    state.headCheck = headCheck;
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
      btn.addEventListener("click", () => {
        const nextDir = sorted && o.sort.dir === "asc" ? "desc" : "asc";
        o.onSort(col.key, nextDir);
      });
      th.append(btn);
    } else {
      th.append(el("span", { text: col.label }));
    }
    hrow.append(th);
  }
  if (o.rowActions && o.rowActions.length) hrow.append(el("th", { class: "col-actions" }, el("span", { class: "sr-only", text: "Row actions" })));
  thead.append(hrow);

  // body rows
  const rowByKey = new Map();
  o.rows.forEach((row, i) => {
    const key = keyOf(row, i);
    rowByKey.set(key, row);
    const tr = el("tr", { tabindex: "0", "data-key": key });
    if (selected.has(key)) tr.setAttribute("aria-selected", "true");
    if (o.selectable) {
      const cb = el("input", { type: "checkbox", "aria-label": "Select row " + key });
      cb.checked = selected.has(key);
      cb.addEventListener("change", () => {
        if (cb.checked) selected.add(key); else selected.delete(key);
        syncSelection();
      });
      tr.append(el("td", { class: "col-check" }, cb));
    }
    for (const col of columns) {
      const td = el("td", {
        class: (col.align === "right" || col.align === "num" ? "num " : "") + (col.mono ? "mono" : ""),
        "data-label": col.label || col.key || "",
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

  // keyboard: j/k row navigation, Enter to open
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

  function syncSelection() {
    const boxes = tbody.querySelectorAll("input[type=checkbox]");
    boxes.forEach((cb, i) => {
      const tr = cb.closest("tr");
      cb.checked = selected.has(tr.dataset.key);
      if (cb.checked) tr.setAttribute("aria-selected", "true");
      else tr.removeAttribute("aria-selected");
    });
    const count = selected.size;
    if (state.headCheck) {
      state.headCheck.checked = count > 0 && count === o.rows.length;
      state.headCheck.indeterminate = count > 0 && count < o.rows.length;
    }
    // bulk bar appears ONLY on selection, with the count
    bulk.textContent = "";
    if (count > 0) {
      bulk.hidden = false;
      bulk.append(el("span", { class: "v2-bulk-count", text: fmt.num(count) + " selected" }));
      for (const act of o.bulkActions || []) {
        bulk.append(el("button", {
          class: "btn sm" + (act.danger ? " danger" : ""),
          onclick: () => act.onRun(Array.from(selected).map((k) => rowByKey.get(k)).filter(Boolean)),
          text: act.label,
        }));
      }
      bulk.append(el("button", { class: "btn ghost sm", onclick: () => { selected.clear(); syncSelection(); }, text: "Clear" }));
    } else {
      bulk.hidden = true;
    }
    if (o.onSelect) {
      o.onSelect(Array.from(selected).map((k) => rowByKey.get(k)).filter(Boolean));
    }
  }
  syncSelection();

  return {
    update(next) {
      if (next && "rows" in next) {
        opts = Object.assign({}, opts, { rows: next.rows });
        V2.ui.table(host, opts);
      }
    },
    destroy() { host.textContent = ""; },
    selected: () => Array.from(selected).map((k) => rowByKey.get(k)).filter(Boolean),
  };
};

/* ── toasts ────────────────────────────────────────────────────────────────── */

const KIND_GLYPH = { ok: "ok", error: "error", info: "running" };

/**
 * Toast — non-critical confirmations only (never the sole place an error lives).
 * @param {string} msg
 * @param {Object} [o]
 * @param {function} [o.undo] shows an Undo button that runs this, then dismisses
 * @param {"info"|"ok"|"error"} [o.kind="info"]
 * @returns {{ dismiss: function(): void }}
 */
V2.toast = function (msg, o) {
  const kind = (o && o.kind) || "info";
  const box = el("div", { class: "toast", "data-kind": kind });
  box.append(el("span", { class: "glyph", "aria-hidden": "true", text: GLYPHS[KIND_GLYPH[kind]] || GLYPHS.idle }));
  box.append(el("span", { class: "msg", text: msg }));
  const state = { dismissed: false };
  const t = setTimeout(dismiss, o && o.undo ? 8000 : 5000);
  box.addEventListener("mouseenter", () => clearTimeout(t));
  function dismiss() {
    if (state.dismissed) return;
    state.dismissed = true;
    box.remove();
  }
  if (o && o.undo) {
    box.append(el("button", { class: "undo", text: "Undo", onclick: () => { dismiss(); o.undo(); } }));
  }
  box.append(el("button", { class: "close", "aria-label": "Dismiss", onclick: dismiss, html: "&times;" }));
  document.getElementById("toasts").append(box);
  return { dismiss };
};

/* ── overlay plumbing (dialog / drawer / menu share Esc + focus restore) ───── */

let openOverlay = null; // { close(fromEsc), restore }

function registerOverlay(overlay) {
  openOverlay = overlay;
  const prev = document.activeElement;
  overlay.restore = () => { if (prev && prev.focus) prev.focus(); };
}

function closeTopOverlay() {
  if (!openOverlay) return false;
  const o = openOverlay;
  o.close();
  return true;
}

function trapFocus(container, ev) {
  const focusables = container.querySelectorAll('a[href], button:not([disabled]), input, select, textarea, [tabindex]:not([tabindex="-1"])');
  if (!focusables.length) return;
  const first = focusables[0];
  const last = focusables[focusables.length - 1];
  if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); }
  else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
}

/**
 * Confirmation dialog with outcome-labelled buttons ("Reject 3 proposals" / "Keep") —
 * never Yes/No, never window.confirm. Focus is trapped; Esc resolves false and focus
 * returns to the trigger.
 * @param {Object} o
 * @param {string} o.title
 * @param {string} [o.body]
 * @param {string} [o.confirmLabel="Confirm"]
 * @param {string} [o.cancelLabel="Cancel"]
 * @param {boolean} [o.danger] renders the confirm button in the danger colour
 * @returns {Promise<boolean>} true only when the confirm button was pressed
 */
V2.confirm = function (o) {
  return new Promise((resolve) => {
    const done = (val) => {
      document.removeEventListener("keydown", onKey, true);
      backdrop.remove();
      if (openOverlay === overlay) { openOverlay = null; if (overlay.restore) overlay.restore(); }
      resolve(val);
    };
    const onKey = (ev) => {
      if (ev.key === "Escape") { ev.stopPropagation(); done(false); }
      else if (ev.key === "Tab") trapFocus(box, ev);
    };
    const box = el("div", {
      class: "v2-dialog", role: "dialog", "aria-modal": "true", "aria-labelledby": "v2-dialog-title",
    });
    box.append(el("h2", { class: "v2-dialog-title", id: "v2-dialog-title", text: o.title }));
    if (o.body) box.append(el("p", { class: "v2-dialog-body", text: o.body }));
    const actions = el("div", { class: "v2-dialog-actions" });
    const cancel = el("button", { class: "btn", text: o.cancelLabel || "Cancel", onclick: () => done(false) });
    const ok = el("button", {
      class: "btn " + (o.danger ? "danger" : "primary"),
      text: o.confirmLabel || "Confirm",
      onclick: () => done(true),
    });
    actions.append(cancel, ok);
    box.append(actions);
    const backdrop = el("div", { class: "overlay-backdrop" }, box);
    backdrop.addEventListener("mousedown", (ev) => { if (ev.target === backdrop) done(false); });
    document.getElementById("overlays").append(backdrop);
    const overlay = { close: () => done(false) };
    registerOverlay(overlay);
    document.addEventListener("keydown", onKey, true);
    ok.focus();
  });
};

/**
 * Right-side drawer for detail views (keeps list context; anything with its own navigation
 * is a route, not a drawer).
 * @param {Object} o
 * @param {string} o.title
 * @param {Node|string} o.content DOM node (preferred) or pre-escaped HTML string
 * @param {function} [o.onClose]
 * @returns {{ close: function(): void }}
 */
V2.ui.drawer = function (o) {
  let closed = false;
  const body = el("div", { class: "v2-drawer-body" });
  if (typeof o.content === "string") body.innerHTML = o.content;
  else if (o.content) body.append(o.content);
  const box = el("aside", { class: "v2-drawer", role: "dialog", "aria-modal": "true", "aria-label": o.title },
    el("div", { class: "v2-drawer-head" },
      el("h2", { class: "v2-drawer-title", text: o.title }),
      el("button", { class: "btn ghost sm", "aria-label": "Close " + o.title, html: "&times;", onclick: () => api.close() })),
    body);
  const backdrop = el("div", { class: "overlay-backdrop" });
  const onKey = (ev) => {
    if (ev.key === "Escape") { ev.stopPropagation(); api.close(); }
    else if (ev.key === "Tab") trapFocus(box, ev);
  };
  const api = {
    close() {
      if (closed) return;
      closed = true;
      document.removeEventListener("keydown", onKey, true);
      box.remove();
      backdrop.remove();
      if (openOverlay === overlay) openOverlay = null;
      if (overlay.restore) overlay.restore();
      if (o.onClose) o.onClose();
    },
  };
  const overlay = { close: () => api.close() };
  backdrop.addEventListener("mousedown", api.close);
  document.getElementById("overlays").append(backdrop, box);
  registerOverlay(overlay);
  document.addEventListener("keydown", onKey, true);
  const f = box.querySelector("button, a, input, [tabindex]");
  if (f) f.focus();
  return api;
};

/**
 * Anchored dropdown menu.
 * @param {HTMLElement} anchor positioned under this element
 * @param {Array<{label: string, danger?: boolean, checked?: boolean, onSelect: function}|{sep: true}>} items
 * @returns {{ close: function(): void }}
 */
V2.ui.menu = function (anchor, items) {
  let closed = false;
  const box = el("div", { class: "v2-menu", role: "menu" });
  for (const item of items) {
    if (item && item.sep) { box.append(el("div", { class: "sep" })); continue; }
    const btn = el("button", {
      role: "menuitem",
      class: item.danger ? "danger" : null,
      text: (item.checked ? "✓ " : "") + item.label,
      onclick: () => { api.close(); if (item.onSelect) item.onSelect(); },
    });
    box.append(btn);
  }
  const r = anchor.getBoundingClientRect();
  document.getElementById("overlays").append(box);
  const mw = box.offsetWidth, mh = box.offsetHeight;
  let x = Math.min(r.left, window.innerWidth - mw - 8);
  let y = r.bottom + 4;
  if (y + mh > window.innerHeight - 8) y = Math.max(8, r.top - mh - 4);
  box.style.left = Math.max(8, x) + "px";
  box.style.top = y + "px";
  const onDocDown = (ev) => { if (!box.contains(ev.target) && ev.target !== anchor) api.close(); };
  const onKey = (ev) => {
    if (ev.key === "Escape") { ev.stopPropagation(); api.close(); }
    else if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      const btns = Array.from(box.querySelectorAll("button"));
      const i = btns.indexOf(document.activeElement);
      const next = ev.key === "ArrowDown" ? (i + 1) % btns.length : (i - 1 + btns.length) % btns.length;
      btns[next].focus();
    }
  };
  const api = {
    close() {
      if (closed) return;
      closed = true;
      document.removeEventListener("mousedown", onDocDown, true);
      document.removeEventListener("keydown", onKey, true);
      box.remove();
      if (openOverlay === overlay) openOverlay = null;
      anchor.focus();
    },
  };
  const overlay = { close: () => api.close() };
  setTimeout(() => document.addEventListener("mousedown", onDocDown, true));
  document.addEventListener("keydown", onKey, true);
  registerOverlay(overlay);
  const first = box.querySelector("button");
  if (first) first.focus();
  return api;
};

/* ── freshness display ─────────────────────────────────────────────────────── */

const freshnessEl = () => document.getElementById("freshness");
let freshness = { ts: null, stale: false };
setInterval(() => renderFreshness(), 1000);

/** @param {number|null} ts epoch seconds of the last good load; null hides the text. */
function setFreshness(ts, o) {
  freshness = { ts, stale: Boolean(o && o.stale) };
  renderFreshness();
}

function renderFreshness() {
  const elx = freshnessEl();
  if (!elx) return;
  if (!freshness.ts) { elx.textContent = ""; elx.classList.remove("is-stale"); return; }
  if (freshness.stale) {
    elx.textContent = "stale since " + fmt.abs(freshness.ts).slice(0, 5) + " — retrying";
    elx.classList.add("is-stale");
  } else {
    elx.textContent = "updated " + fmt.rel(freshness.ts);
    elx.classList.remove("is-stale");
  }
  elx.title = fmt.abs(freshness.ts);
}

/* ── polling manager ───────────────────────────────────────────────────────── */

const POLL_MAX_BACKOFF_MS = 60000;

/**
 * Poll only while this route is visible and the document is shown; exponential backoff on
 * errors (max 60 s); the tab keeps its last good data on screen — on failure the shell
 * marks freshness "stale since HH:MM — retrying" instead of blanking anything.
 * @param {function(): (void|Promise<void>)} fn loader; call ctx.setFreshness(...) inside on success
 * @param {number} ms base interval
 * @returns {{ stop: function(): void }}
 */
function makePoller(fn, ms) {
  const state = { stopped: false, timer: null, failures: 0, base: ms, inFlight: false };
  function schedule(delay) {
    if (state.stopped) return;
    clearTimeout(state.timer);
    state.timer = setTimeout(tick, delay);
  }
  async function tick() {
    if (state.stopped) return;
    if (document.hidden) { schedule(1000); return; } // wait for the tab to come back
    if (state.inFlight) { schedule(state.base); return; }
    state.inFlight = true;
    try {
      await fn();
      state.failures = 0;
      schedule(state.base);
    } catch (e) {
      state.failures += 1;
      setFreshness(freshness.ts || Date.now() / 1000, { stale: true });
      schedule(Math.min(state.base * Math.pow(2, state.failures), POLL_MAX_BACKOFF_MS));
    } finally {
      state.inFlight = false;
    }
  }
  function onVisible() { if (!document.hidden && !state.stopped) tick(); }
  document.addEventListener("visibilitychange", onVisible);
  tick();
  return {
    stop() {
      state.stopped = true;
      clearTimeout(state.timer);
      document.removeEventListener("visibilitychange", onVisible);
    },
  };
}

/* ── router ────────────────────────────────────────────────────────────────── */

let activeCtx = null;

function parseHash() {
  let h = location.hash.replace(/^#/, "");
  if (!h || h === "/") h = "/overview";
  const q = h.indexOf("?");
  const pathPart = (q === -1 ? h : h.slice(0, q)) || "/";
  const raw = pathPart.replace(/^\//, "") || "overview";
  const id = registry.has(raw) ? raw : (ALIASES[raw] || raw);
  const params = {};
  if (q !== -1) for (const [k, v] of new URLSearchParams(h.slice(q + 1))) params[k] = v;
  return { id: registry.has(id) ? id : "overview", params };
}

function buildHash(id, params) {
  const p = new URLSearchParams();
  for (const k of Object.keys(params || {})) {
    const v = params[k];
    if (v !== undefined && v !== null && v !== "") p.set(k, v);
  }
  const s = p.toString();
  return "#/" + id + (s ? "?" + s : "");
}

let hideFullNameTip;

function onRouteChange() {
  hideFullNameTip?.();
  const { id, params } = parseHash();
  const spec = registry.get(id);

  if (activeCtx) {
    const prev = activeCtx;
    activeCtx = null;
    try {
      prev.destroy();
    } catch (e) {
      console.error("[SantaWork v2] destroy failed:", e);
    }
  }
  const main = document.getElementById("page");
  main.textContent = "";
  main.className = "page";

  const pollers = [];
  const ctx = {
    id,
    params,
    root: main,
    actions: document.getElementById("page-actions"),
    /** Update view state in the URL so reload/back/share restore it. */
    setParams(patch, o) {
      const next = Object.assign({}, ctx.params);
      for (const k of Object.keys(patch)) {
        const v = patch[k];
        if (v === undefined || v === null || v === "") delete next[k];
        else next[k] = String(v);
      }
      ctx.params = next;
      const hash = buildHash(id, next);
      if (o && o.replace) history.replaceState(null, "", hash);
      else history.pushState(null, "", hash);
      const search = document.getElementById("page-search");
      if (search && document.activeElement !== search && "q" in patch) search.value = next.q || "";
    },
    setFreshness,
    poll: (fn, ms) => { const p = makePoller(fn, ms); pollers.push(p); return p; },
    toast: V2.toast,
    confirm: V2.confirm,
    announce,
  };
  ctx.destroy = () => {
    pollers.forEach((p) => { try { p.stop(); } catch { /* ignore */ } });
    if (spec && typeof spec.unmount === "function") {
      try {
        spec.unmount();
      } catch (e) {
        console.error("[SantaWork v2] unmount failed for " + id + ":", e);
      }
    }
    ctx.actions.textContent = "";
  };
  activeCtx = ctx;

  document.getElementById("page-title").textContent = spec.title;
  document.getElementById("page-purpose").textContent = spec.purpose || "";
  document.getElementById("page-search").value = params.q || "";
  document.title = spec.title + " · SantaWork";

  for (const a of document.querySelectorAll(".nav-item")) {
    if (a.dataset.nav === id) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  syncWorkspaceChrome(id);
  syncLoopAlert();

  try {
    spec.mount(main, ctx);
    main.classList.add("page");
  } catch (e) {
    console.error("[SantaWork v2] mount failed for " + id + ":", e);
    pollers.forEach((p) => { try { p.stop(); } catch { /* ignore */ } });
    main.textContent = "";
    main.className = "page";
    V2.ui.error(main, {
      what: "Couldn't open " + spec.title,
      why: (e && e.message) || String(e),
      onRetry: () => onRouteChange(),
    });
  }

  const h1 = document.getElementById("page-title");
  h1.focus({ preventScroll: true });
  announce(spec.title + " — " + (spec.purpose || ""));
}

function announce(text) {
  const live = document.getElementById("live");
  live.textContent = "";
  setTimeout(() => { live.textContent = text; }, 30);
}

/* ── nav + shell chrome: workspaces (rail · sub-tab bar · bottom bar) ───── */

const ICONS = {
  now: '<path d="M1.5 9h3l2-5 4 9 2-4h3"/>',
  chat: '<path d="M2.5 3.5h12v8h-7l-3.5 3v-3h-1.5z"/>',
  runs: '<path d="M5 3.5l8 5-8 5z"/>',
  models: '<path d="M8.5 2l6 3.25v6.5L8.5 15l-6-3.25v-6.5z"/><path d="M2.5 5.25l6 3.25 6-3.25M8.5 8.5V15"/>',
  brain: '<path d="M8.5 2.5L15 6l-6.5 3.5L2 6z"/><path d="M2 9.5L8.5 13 15 9.5"/>',
  mesh: '<path d="M4 5l9 1-5 7z"/><circle cx="4" cy="5" r="2"/><circle cx="13" cy="6" r="2"/><circle cx="8" cy="13" r="2"/>',
  settings: '<path d="M2 4h13M2 8.5h13M2 13h13M5 2v4m7 0v5m-5 0v4"/>',
  dot: '<circle cx="8.5" cy="8.5" r="2.5"/>',
};
ICONS.network = ICONS.mesh;
const WORKSPACES = [
  { id: "now", label: "Now", def: "overview", tabs: ["overview"] },
  { id: "chat", label: "Chat", def: "chat", tabs: ["chat"] },
  { id: "runs", label: "Runs", def: "swarm", tabs: ["swarm", "pipelines", "agents"] },
  { id: "models", label: "Models", def: "pool", tabs: ["pool", "providers"] },
  { id: "network", label: "Network", def: "mesh", tabs: ["mesh"] },
  { id: "settings", label: "Settings", def: "settings", tabs: ["settings", "proxies"] },
  { id: "brain", label: "Brain", def: "knowledge", tabs: ["knowledge", "memory", "skills", "codeindex"] },
];
const SUB_LABELS = { swarm: "Live Ops", pipelines: "Pipelines", agents: "Agents & Mail",
  pool: "Pools", providers: "Providers & Proxy", knowledge: "Gate", memory: "Memory", skills: "Skills", codeindex: "Index",
  settings: "General & Services", proxies: "Proxy Pool" };
const ALIASES = { now: "overview", runs: "swarm", models: "pool", brain: "knowledge", network: "mesh", mesh: "mesh" };
const NO_SEARCH = new Set(["overview", "chat", "pipelines", "providers", "mesh", "settings", "proxies", "network"]); // tabs that ignore ?q=
const ALERT_STATES = new Set(["warn", "error", "running"]);
const RAIL_KEY = "santa.v3.rail";
const metaState = new Map(); // tabId -> last navMeta state (bottom-bar dots)

function icon(name) {
  return el("span", { class: "nav-icon", "aria-hidden": "true",
    html: '<svg width="17" height="17" viewBox="0 0 17 17" fill="none" stroke="currentColor" stroke-width="1.5" '
      + 'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + ICONS[name] + "</svg>" });
}

function wsOf(id) { return WORKSPACES.find((w) => w.tabs.includes(id)) || null; }

function navItem(spec, label, iconName, extraClass) {
  return el("a", { class: "nav-item" + (extraClass || ""), href: "#/" + spec.id, "data-nav": spec.id, title: label },
    iconName ? icon(iconName) : null,
    el("span", { class: "nav-label", text: label }),
    el("span", { class: "nav-meta", "data-nav-meta": spec.id }));
}

function buildNav() {
  const nav = document.getElementById("nav");
  nav.textContent = "";
  const placed = new Set();
  const bottom = document.getElementById("bottom-nav");
  if (bottom) bottom.textContent = "";
  for (const w of WORKSPACES) {
    const specs = w.tabs.map((id) => registry.get(id)).filter(Boolean);
    if (!specs.length) continue;
    specs.forEach((s) => placed.add(s.id));
    const box = el("div", { class: "nav-group nav-ws", "data-ws": w.id });
    if (specs.length === 1) {
      box.append(navItem(specs[0], w.label, w.id));
    } else {
      box.append(el("a", { class: "nav-ws-head", href: "#/" + (registry.has(w.def) ? w.def : specs[0].id),
        "data-ws-head": w.id, title: w.label }, icon(w.id), el("span", { class: "nav-label", text: w.label })));
      for (const s of specs) box.append(navItem(s, SUB_LABELS[s.id] || s.title, null, " nav-sub"));
    }
    nav.append(box);
    if (bottom) {
      bottom.append(el("a", { class: "bn-item", href: "#/" + (registry.has(w.def) ? w.def : specs[0].id), "data-ws": w.id },
        icon(w.id), el("span", { class: "bn-label", text: w.label }), el("span", { class: "bn-dot", "aria-hidden": "true" })));
    }
  }
  if (bottom) bottom.style.gridTemplateColumns = `repeat(${bottom.childElementCount}, minmax(0, 1fr))`;
  // Tabs outside the workspaces (plugins, tests) keep their own group.
  const groups = [];
  for (const spec of registry.values()) {
    if (placed.has(spec.id)) continue;
    const name = spec.group || "More";
    let g = groups.find((x) => x.name === name);
    if (!g) { g = { name, items: [] }; groups.push(g); }
    g.items.push(spec);
  }
  for (const g of groups) {
    const box = el("div", { class: "nav-group nav-extra" }, el("div", { class: "nav-group-title", text: g.name }));
    for (const spec of g.items) box.append(navItem(spec, spec.title, "dot"));
    nav.append(box);
  }
  const sidebar = document.getElementById("sidebar");
  if (sidebar && !document.getElementById("sidebar-foot")) {
    const foot = el("div", { class: "sidebar-foot", id: "sidebar-foot" },
      el("span", { class: "chip", id: "drawer-source-chip", hidden: "" }),
      el("button", { class: "btn ghost", id: "drawer-theme-btn", onclick: cycleTheme }));
    sidebar.append(foot);
    applyTheme();
  }
}

/** Active workspace marks, sub-tab bar, bottom bar and search visibility for route `id`. */
function syncWorkspaceChrome(id) {
  const ws = wsOf(id);
  const nav = document.getElementById("nav");
  if (nav) {
    for (const g of nav.querySelectorAll(".nav-ws")) g.classList.toggle("is-active", Boolean(ws && g.dataset.ws === ws.id));
  }
  const bottom = document.getElementById("bottom-nav");
  if (bottom) {
    for (const a of bottom.querySelectorAll(".bn-item")) {
      if (ws && a.dataset.ws === ws.id) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    }
  }
  const bar = document.getElementById("subnav-bar");
  if (bar) {
    bar.textContent = "";
    const specs = ws ? ws.tabs.filter((t) => registry.has(t)) : [];
    bar.hidden = specs.length < 2;
    for (const t of bar.hidden ? [] : specs) {
      const a = el("a", { class: "subnav-item", href: "#/" + t, "data-subnav": t },
        el("span", { text: SUB_LABELS[t] || registry.get(t).title }),
        el("span", { class: "subnav-meta", "data-subnav-meta": t }));
      if (t === id) a.setAttribute("aria-current", "page");
      bar.append(a);
    }
  }
  const search = document.getElementById("page-search");
  const box = search && typeof search.closest === "function" ? search.closest(".search-box") : null;
  if (box) box.hidden = NO_SEARCH.has(id);
  syncMetaMirrors();
}

/** Mirror sidebar badges into the sub-tab bar; status dots on bottom-bar / rail workspaces. */
function syncMetaMirrors() {
  const bar = document.getElementById("subnav-bar");
  if (bar && !bar.hidden) {
    for (const m of bar.querySelectorAll(".subnav-meta")) {
      const slot = document.querySelector('[data-nav-meta="' + m.dataset.subnavMeta + '"]');
      m.textContent = slot ? slot.textContent.replace(/^[●▲■○◐]\s*/, "") : "";
    }
  }
  const alerting = (w) => w.tabs.some((t) => ALERT_STATES.has(metaState.get(t)));
  const bottom = document.getElementById("bottom-nav");
  const nav = document.getElementById("nav");
  for (const host of [bottom, nav]) {
    if (!host) continue;
    for (const n of host.querySelectorAll(".bn-item, .nav-ws")) {
      const w = WORKSPACES.find((x) => x.id === n.dataset.ws);
      if (w && alerting(w)) n.setAttribute("data-alert", ""); else n.removeAttribute("data-alert");
    }
  }
}

function applyRail() {
  const collapsed = store.get(RAIL_KEY) === "collapsed";
  document.documentElement.classList.toggle("rail-collapsed", collapsed);
  const btn = document.getElementById("rail-toggle-btn");
  if (btn) {
    btn.setAttribute("aria-expanded", String(!collapsed));
    btn.setAttribute("aria-label", collapsed ? "Expand sidebar" : "Collapse sidebar");
  }
}

function toggleRail() {
  store.set(RAIL_KEY, store.get(RAIL_KEY) === "collapsed" ? "expanded" : "collapsed");
  applyRail();
}

/* ── command palette (⌘K / Ctrl+K / #cmd-btn) ──────────────────────────────── */

function paletteItems() {
  const go = (hash) => () => { location.hash = hash; };
  const items = WORKSPACES.filter((w) => registry.has(w.def))
    .map((w) => ({ label: w.label, hint: "Workspace", run: go("#/" + w.def) }));
  for (const spec of registry.values()) {
    const w = wsOf(spec.id);
    items.push({ label: (w && SUB_LABELS[spec.id]) || spec.title,
      hint: (w ? w.label + " · " : "") + spec.title, run: go("#/" + spec.id) });
  }
  items.push({ label: "New chat", hint: "Action", run: go("#/chat?new=1") },
    { label: "Switch theme", hint: "Action", run: cycleTheme },
    { label: "Toggle sidebar rail", hint: "Action", run: toggleRail });
  if (Array.isArray(V2.meshNodes) && V2.meshNodes.length > 1) {
    for (const n of V2.meshNodes) {
      const roleTag = (n.role || "").toUpperCase();
      const localTag = n.node_id === V2.gatewayNodeId ? " · This Machine" : "";
      items.push({
        label: "View Machine: " + (n.node_name || n.node_id),
        hint: "Mesh · " + roleTag + localTag,
        run: () => V2.switchMeshNode(n.node_id, V2.gatewayNodeId),
      });
    }
  }
  return items;
}

function openPalette() {
  if (openOverlay && openOverlay.palette) return;
  closeTopOverlay();
  const items = paletteItems();
  const input = el("input", { type: "search", class: "cmdk-input", placeholder: "Go to page or run action…",
    autocomplete: "off", role: "combobox", "aria-expanded": "true", "aria-controls": "cmdk-list",
    "aria-label": "Search pages and actions" });
  const list = el("ul", { class: "cmdk-list", id: "cmdk-list", role: "listbox", "aria-label": "Results" });
  const box = el("div", { class: "v2-dialog cmdk", role: "dialog", "aria-modal": "true", "aria-label": "Command palette" }, input, list);
  const backdrop = el("div", { class: "overlay-backdrop cmdk-backdrop" }, box);
  const state = { shown: [], idx: 0 };
  function render() {
    const q = input.value.trim().toLowerCase();
    state.shown = items.filter((it) => (it.label + " " + it.hint).toLowerCase().includes(q));
    state.idx = Math.max(0, Math.min(state.idx, state.shown.length - 1));
    list.textContent = "";
    state.shown.forEach((it, i) => {
      list.append(el("li", { class: "cmdk-item", role: "option", id: "cmdk-opt-" + i, "aria-selected": String(i === state.idx),
        onclick: () => run(it) }, el("span", { text: it.label }), el("span", { class: "cmdk-hint", text: it.hint })));
    });
    if (!state.shown.length) list.append(el("li", { class: "cmdk-empty", text: "No matches" }));
    if (state.shown.length) input.setAttribute("aria-activedescendant", "cmdk-opt-" + state.idx);
    else input.removeAttribute("aria-activedescendant");
  }
  function close() {
    backdrop.remove();
    if (openOverlay === overlay) { openOverlay = null; if (overlay.restore) overlay.restore(); }
  }
  function run(it) { close(); it.run(); }
  input.addEventListener("input", () => { state.idx = 0; render(); });
  input.addEventListener("keydown", (ev) => {
    const n = state.shown.length;
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      if (n) state.idx = (state.idx + (ev.key === "ArrowDown" ? 1 : n - 1)) % n;
      render();
    } else if (ev.key === "Enter") {
      ev.preventDefault();
      if (n) run(state.shown[state.idx]);
    } else if (ev.key === "Escape") {
      ev.preventDefault(); ev.stopPropagation(); close();
    } else if (ev.key === "Tab") {
      ev.preventDefault(); // single focus stop: the dialog traps focus on its input
    }
  });
  backdrop.addEventListener("mousedown", (ev) => { if (ev.target === backdrop) close(); });
  const overlay = { close, palette: true };
  document.getElementById("overlays").append(backdrop);
  registerOverlay(overlay);
  render();
  input.focus();
}

/** Hide the bottom bar while the on-screen keyboard is up (visualViewport shrinks under it). */
function watchKeyboard() {
  // The resize listener lives only while a text field has focus, so tabs that count
  // visualViewport listeners (chat) see none of the shell's once they unmount.
  const state = { vv: null };
  const typing = () => {
    const a = document.activeElement;
    return Boolean(a && (a.tagName === "INPUT" || a.tagName === "TEXTAREA"));
  };
  const update = () => {
    const vv = state.vv;
    document.documentElement.classList.toggle("is-kb-open", Boolean(vv && typing() && vv.height < window.innerHeight - 130));
  };
  const sync = () => {
    const want = typing() ? window.visualViewport : null;
    if (want !== state.vv) {
      if (state.vv) state.vv.removeEventListener("resize", update);
      state.vv = want && typeof want.addEventListener === "function" ? want : null;
      if (state.vv) state.vv.addEventListener("resize", update);
    }
    update();
  };
  document.addEventListener("focusin", sync);
  document.addEventListener("focusout", () => setTimeout(sync, 50));
}

async function refreshNavMeta(status) {
  const requests = new Map([["/api/status", Promise.resolve(status)]]);
  const shared = {
    status,
    get(path, query) {
      const key = path + qs(query, true);
      if (!requests.has(key)) requests.set(key, Promise.resolve().then(() => V2.api.get(path, query)));
      return requests.get(key);
    },
  };
  await Promise.allSettled(Array.from(registry.values(), async (spec) => {
    if (typeof spec.navMeta !== "function") return;
    const slot = document.querySelector('[data-nav-meta="' + spec.id + '"]');
    if (!slot) return;
    let timeout;
    try {
      const meta = await Promise.race([
        Promise.resolve().then(() => spec.navMeta(shared)),
        new Promise((_, rej) => { timeout = setTimeout(() => rej(new Error("navMeta timeout")), 3000); }),
      ]);
      slot.textContent = "";
      metaState.set(spec.id, (meta && meta.state) || "");
      if (!meta || (!meta.text && !meta.state)) return;
      if (meta.state) slot.append(V2.ui.status(meta.state, meta.text || ""));
      else slot.textContent = meta.text;
    } catch (e) {
      console.error("[SantaWork v2] navMeta failed for " + spec.id + ":", e);
      slot.textContent = "";
      metaState.delete(spec.id);
    } finally {
      clearTimeout(timeout);
    }
  }));
  syncMetaMirrors();
}

/** Global shell poll: swarm chip, source chip, loop alert, nav metas. */
function startShellPoll() {
  const load = async () => {
    const s = await V2.api.get("/api/status");
    renderSwarmChip(s);
    renderLoopAlert(s);
    setFreshness(Date.now() / 1000);
    await refreshNavMeta(s);
    refreshGatewayMeshNodes().catch(() => {});
  };
    makePoller(() => load().catch((e) => { renderSwarmChip(null); refreshGatewayMeshNodes().catch(() => {}); throw e; }), 10000);
}

async function refreshGatewayMeshNodes() {
  if (typeof fetch !== "function") return;
  let resp;
  try {
    // Unprefixed root `/api/mesh/nodes` always queries the local gateway host serving this window.
    resp = await fetch("/api/mesh/nodes");
  } catch {
    return;
  }
  if (!resp || !resp.ok) return;
  let data = null;
  try { data = await resp.json(); } catch { return; }
  if (!data || !Array.isArray(data.nodes)) return;
  V2.gatewayNodeId = data.node_id || null;
  V2.meshNodes = data.nodes;
  renderMeshNodeChip(data);
}

function renderMeshNodeChip(gateway) {
  const chip = document.getElementById("mesh-node-chip");
  if (!chip) return;
  const nodes = Array.isArray(gateway && gateway.nodes) ? gateway.nodes : [];
  const gwId = (gateway && gateway.node_id) || "";
  const activeId = MESH_VIEW_NODE || gwId;
  const isRemote = Boolean(MESH_VIEW_NODE && MESH_VIEW_NODE !== gwId);
  const inNativeApp = Boolean(
    typeof window !== "undefined" &&
    (window.webkit?.messageHandlers?.santaworkRoute || window.webkit?.messageHandlers?.santaworkNode)
  );

  // Inside the native SantaWork app, the native header bar already renders the machine switcher;
  // only show the web topbar chip when viewing a remote node so the remote context is unmistakable.
  if ((nodes.length <= 1 && !isRemote) || (inNativeApp && !isRemote)) {
    chip.hidden = true;
    chip.textContent = "";
    return;
  }

  chip.hidden = false;
  chip.classList.toggle("is-remote", isRemote);
  chip.textContent = "";

  const prefix = el("span", { text: isRemote ? "⇄ Viewing:" : "Machine:" });
  const sel = el("select", { class: "mesh-node-select", "aria-label": "Switch dashboard machine" });
  let foundActive = false;
  for (const n of nodes) {
    const role = n.role === "master" ? "MASTER" : (n.role === "peer" ? "PEER" : "LOCAL");
    const tag = n.node_id === gwId ? " (this machine)" : "";
    const opt = el("option", { value: n.node_id, text: (n.node_name || n.node_id) + " · " + role + tag });
    if (n.node_id === activeId) {
      opt.selected = true;
      foundActive = true;
    }
    sel.append(opt);
  }
  if (!foundActive && activeId) {
    const opt = el("option", { value: activeId, text: activeId + " (remote)" });
    opt.selected = true;
    sel.append(opt);
  }
  sel.addEventListener("change", () => V2.switchMeshNode(sel.value, gwId));
  chip.append(prefix, sel);

  if (isRemote && gwId) {
    chip.append(el("button", {
      type: "button",
      class: "mesh-node-back",
      text: "↩ Local",
      title: "Return to local machine dashboard",
      onclick: () => V2.switchMeshNode(gwId, gwId),
    }));
  }
}

function renderSwarmChip(s) {
  const chip = document.getElementById("swarm-chip");
  chip.textContent = "";
  if (!s) { chip.append(V2.ui.status("error", "dashboard offline")); return; }
  const workers = s.workers || [];
  const running = workers.filter((w) => (w.status || "").toLowerCase() === "running").length;
  chip.append(V2.ui.status(running ? "running" : "idle", running ? running + " workers" : "no workers"));
  const hasGit = Boolean(s.git && s.git.branch && s.git.branch !== "unknown");
  const gitText = hasGit ? (s.git.branch + "@" + s.git.head) : "";
  for (const id of ["source-chip", "drawer-source-chip"]) {
    const src = document.getElementById(id);
    if (!src) continue;
    if (hasGit) {
      src.textContent = "";
      src.hidden = false;
      src.append(el("span", { class: "mono", text: gitText }));
    } else {
      src.hidden = true;
    }
  }
}

function syncLoopAlert() {
  const slot = document.getElementById("loop-alert-slot");
  const caution = document.getElementById("loop-caution");
  if (!slot || !caution) return;
  slot.hidden = activeCtx?.id !== "overview";
  caution.hidden = !slot.hidden || !slot.childElementCount;
}

function renderLoopAlert(s) {
  const slot = document.getElementById("loop-alert-slot");
  slot.textContent = "";
  const active = s && s.observability && s.observability.loops_detected;
  if (!active) return syncLoopAlert();
  const box = el("div", { class: "loop-alert", role: "alert" });
  box.append(V2.ui.status("error", "Loop detected"));
  box.append(el("div", { class: "loop-alert-text" },
    el("strong", { text: "An agent is repeating the same tool call." }),
    " Same tool input fired 3+ times within 60 s (active in the last 5 min). Open ",
    el("a", { href: "#/swarm", text: "Swarm" }), " to find the agent."));
  slot.append(box);
  syncLoopAlert();
}

/* ── global keyboard: "/" search, "g"+letter jump, Esc closes overlays ─────── */

let gArmed = 0;

function onGlobalKey(ev) {
  const t = ev.target;
  const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable);

  if ((ev.metaKey || ev.ctrlKey) && !ev.altKey && !ev.shiftKey && (ev.key === "k" || ev.key === "K")) {
    ev.preventDefault();
    openPalette();
    return;
  }

  if (ev.key === "Escape") {
    if (closeTopOverlay()) return;
    const sidebar = document.getElementById("sidebar");
    if (sidebar.classList.contains("open")) {
      sidebar.classList.remove("open");
      document.getElementById("menu-btn").setAttribute("aria-expanded", "false");
      document.getElementById("menu-btn").focus();
    }
    if (typing) { t.blur(); }
    return;
  }
  if (typing || ev.metaKey || ev.ctrlKey || ev.altKey) return;

  if (ev.key === "/") {
    const search = document.getElementById("page-search");
    const box = typeof search.closest === "function" ? search.closest(".search-box") : null;
    if (box && box.hidden) return;
    ev.preventDefault();
    search.focus();
    search.select();
    return;
  }
  if (ev.key === "g") { gArmed = Date.now(); return; }
  if (Date.now() - gArmed < 1500 && ev.key.length === 1) {
    for (const spec of registry.values()) {
      if (spec.keys && spec.keys === ev.key) {
        gArmed = 0;
        location.hash = "#/" + spec.id;
        return;
      }
    }
  }
}

/* ── search box ↔ ?q= param ────────────────────────────────────────────────── */

let searchTimer = null;

function bindSearch() {
  const search = document.getElementById("page-search");
  search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      if (activeCtx) activeCtx.setParams({ q: search.value }, { replace: false });
    }, 250);
  });
  search.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") { search.value = activeCtx ? (activeCtx.params.q || "") : ""; search.blur(); }
    if (ev.key === "Enter" && activeCtx) activeCtx.setParams({ q: search.value });
  });
}

/* ── boot ──────────────────────────────────────────────────────────────────── */

function bindFullNameTip() {
  if (!document.body?.appendChild) return;
  const tip = el("div", { id: "v3-hover-tip", class: "v3-hover-tip", role: "tooltip" });
  tip.hidden = true;
  document.body.appendChild(tip);

  const coarse = window.matchMedia?.("(pointer: coarse)");
  const anchorFor = (target) => target?.closest?.("[data-full-name]");
  let active, description;

  function hide() {
    if (!active) return;
    if (active.dataset._savedTitle !== undefined) {
      active.setAttribute("title", active.dataset._savedTitle);
      delete active.dataset._savedTitle;
    }
    if (description === null) active.removeAttribute("aria-describedby");
    else active.setAttribute("aria-describedby", description);
    tip.hidden = true;
    active = null;
  }

  function show(ev) {
    if (ev.pointerType === "touch") return;
    const anchor = anchorFor(ev.target);
    if (!anchor || anchor === active || anchor === anchorFor(ev.relatedTarget)) return;
    const name = anchor.getAttribute("data-full-name");
    if (!name) return;
    hide();
    active = anchor;
    const title = anchor.getAttribute("title");
    if (title !== null) {
      anchor.dataset._savedTitle = title;
      anchor.removeAttribute("title");
    }
    description = anchor.getAttribute("aria-describedby");
    tip.textContent = name;
    tip.hidden = false;
    tip.scrollTop = 0;
    anchor.setAttribute("aria-describedby", description ? description + " " + tip.id : tip.id);

    const box = anchor.getBoundingClientRect();
    const { width, height } = tip.getBoundingClientRect();
    const margin = 8;
    const right = window.innerWidth - margin;
    const bottom = window.innerHeight - margin;
    const below = box.bottom + margin;
    const above = box.top - margin - height;
    const top = below + height > bottom && above >= margin ? above : below;
    tip.style.left = Math.max(margin, Math.min(box.left, right - width)) + "px";
    tip.style.top = Math.max(margin, Math.min(top, bottom - height)) + "px";
  }

  function leave(ev) {
    if (active && active === anchorFor(ev.target) && active !== anchorFor(ev.relatedTarget)) hide();
  }

  document.addEventListener("pointerover", show);
  document.addEventListener("focusin", show);
  document.addEventListener("pointerout", leave);
  document.addEventListener("focusout", leave);
  document.addEventListener("scroll", (ev) => { if (ev.target !== tip) hide(); }, true);
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") hide();
    if (active && tip.scrollHeight > tip.clientHeight && (ev.key === "PageUp" || ev.key === "PageDown")) {
      ev.preventDefault();
      tip.scrollTop += ev.key === "PageUp" ? -tip.clientHeight : tip.clientHeight;
    }
  }, true);
  document.addEventListener("pointerdown", (ev) => {
    if ((coarse?.matches || ev.pointerType === "touch") && anchorFor(ev.target) !== active) hide();
  }, true);
  document.addEventListener("click", (ev) => {
    if (coarse?.matches || ev.pointerType === "touch") hide();
  }, true);
  window.addEventListener("resize", hide);
  return hide;
}

function boot() {
  hideFullNameTip = bindFullNameTip();
  applyTheme();
  applyRail();
  if (typeof navigator !== "undefined" && /SantaWork-Mobile/i.test(navigator.userAgent || "")) {
    document.documentElement.classList.add("is-ios-app");
  }
  document.getElementById("theme-btn").addEventListener("click", cycleTheme);
  const cmdBtn = document.getElementById("cmd-btn");
  if (cmdBtn) cmdBtn.addEventListener("click", openPalette);
  const railBtn = document.getElementById("rail-toggle-btn");
  if (railBtn) railBtn.addEventListener("click", toggleRail);
  watchKeyboard();
  document.getElementById("menu-btn").addEventListener("click", () => {
    const sidebar = document.getElementById("sidebar");
    const open = sidebar.classList.toggle("open");
    document.getElementById("menu-btn").setAttribute("aria-expanded", String(open));
    if (open) {
      const f = sidebar.querySelector("a, button");
      if (f) f.focus();
    }
  });
  document.addEventListener("click", (ev) => {
    // close the mobile drawer when a nav link inside it is used
    const sidebar = document.getElementById("sidebar");
    if (sidebar.classList.contains("open") && ev.target.closest(".nav-item, .nav-ws-head")) {
      sidebar.classList.remove("open");
      document.getElementById("menu-btn").setAttribute("aria-expanded", "false");
    }
  });

  buildNav();
  bindSearch();
  window.addEventListener("hashchange", onRouteChange);
  document.addEventListener("keydown", onGlobalKey);
  onRouteChange();
  startShellPoll();
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
else boot();

})();

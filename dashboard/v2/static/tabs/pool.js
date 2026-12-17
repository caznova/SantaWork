/* Tab type: admin-action — edit and save the fast and pinned pool modes and pinned job cards (write path).
   Design: catalog left (pooled workers first, boss-only models last); right of it, fast pool (full width,
   equal turns, configurable effort default low); below it, the pinned panel (always enabled): a wrapping grid
   of job cards. A job card holds optional title/description, its job NAMES as chips (unique across every card,
   Jev picks among the names) and ONE model list shared by every name in the card (a pick is a uniform random
   draw among the card's eligible models, skipping recently failed ones). Default boss picks a card whose model
   list Agent Mail uses with the same card selection logic. Priority pinned > fast. Everything goes through one
   draft / Save / Discard / 409 flow and the 4 s refresh never clobbers an unsaved draft. */
(function () {
"use strict";

/* ── module state (survives remount so a route round-trip keeps the draft) ── */

let saved = null;       // { fast, fast_effort, enabled, pinned: {jev, default_job, default_boss, cards}, hash }
let draft = null;       // clone of saved; the editor mutates this
let catalog = null;     // /api/models/catalog + _at (ms)
let conflict = false;   // config changed on disk while draft is dirty
let history = [];
let cooldowns = {};     // active usage-limit cooldowns from /api/pools/config (outside the config hash)
let benchedNote = null; // one-line header note while ≥1 model is benched
let rowErrs = new Map(); // "<section>:<provider>/<model>" / "card:<i>:name:<n>" -> message
let inlineNotices = new Map(); // "fast" | "card:<i>" -> { kind: "warn"|"error", text }
let saving = false;
let rootEl = null;
let rootCtx = null;
let mountSeq = 0;
let bootSkeleton = null;
let catalogBox = null, countEl = null, changesBox = null, histBox = null;
let statusSlot = null, saveBtn = null, discardBtn = null, resetBtn = null;
let stickyBar = null, stickyCount = null, stickySave = null, stickyDiscard = null;
let modelDrawer = null;
let fastBox = null, pinnedBox = null;
let fastEffortSel = null, fastTierNote = null;
let modeTicks = {};     // "fast" | "pinned" -> checkbox
let modeReason = null;
let jevBox = null, privacyBox = null, fallbackBox = null, defaultSel = null;
let pinAdd = null;        // { value } while the "+ Add card" field is open
let expandedName = null;  // "cardIndex:name" whose own description is open
let pendingFocus = null;  // data-fk of the control to focus after the next pinned rebuild
let usageBox = null, usageCaptionEl = null, usageSummaryEl = null, usageSegBtns = {};
let usageData = null, usageErr = null, usageLoading = false;
let usageWindow = "24h";
let searchListener = null, navClickOff = null;

const POOLS = ["fast"];
const POOL_VIEWS = { pinned: "Pinned", fast: "Fast", usage: "Usage" };
const MODES = ["fast", "pinned"];
const DEFAULT_ENABLED = ["fast", "pinned"];
const FAST_EFFORTS = ["low", "medium", "high"];
const DEFAULT_CLIS = ["pi", "maki"];
const DEFAULT_CLI_LABELS = { pi: "Pi", maki: "Maki" };
const DEFAULT_SWARM_CLI = "maki";
const DEFAULT_FAST_EFFORT = "low";
const JOB_RE = /^[a-z0-9][a-z0-9_-]*$/; // mirrors server.py PINNED_JOB_RE
const JOB_MAX = 32;
const NAMES_CAP = 254;   // decision model takes up to 255 options, one of them "none"
const TITLE_MAX = 60;
const DESC_MAX = 300;
const TIER_ORDER = ["minimal", "low", "medium", "high", "xhigh", "max"];
const WORKER_CLIS = new Set(["agy", "muse", "claude", "codex"]);
const CLI_GROUP_LABELS = { claude: "Claude Subscription", codex: "Codex Subscription", agy: "agy", muse: "muse" };
const NAMED_EFFORT = /-(minimal|low|medium|high|xhigh|max)$/;
const MUSE_BADGE = "muse: no main checkout / sockets";
const PRIORITY_LINE = "Priority: pinned (always on), then fast. Fast is used only for tasks marked fast or blocking other tasks.";
const FAST_EFFORT_CAPTION = "Every task from this pool runs at this effort; spec effort is ignored.";
const PINNED_EFFORT_CAPTION = "Effort is set per task in the spec (low, medium or high; medium if missing).";
const AGY_UNAVAILABLE_NOTE = "agy tier list unavailable - not checked";
const JEV_PRIVACY = "Sends each pinned task's title and first 500 characters of its prompt, plus job names and descriptions, to the configured decision model (Settings → Job Decision Model).";
const JEV_FALLBACK = "If the decision model is unavailable, the task uses its job or the default job.";
const CATALOG_TTL_MS = 300000;
const USAGE_POLL_MS = 15000;
const USAGE_WIN_KEY = "santa.v2.pool.window";
const USAGE_WINDOWS = [
  { id: "24h", label: "24 h" },
  { id: "7d", label: "7 d" },
];

const localStore = {
  mem: {},
  get(k) {
    try { return localStorage.getItem(k) ?? this.mem[k] ?? null; }
    catch { return this.mem[k] ?? null; }
  },
  set(k, v) {
    this.mem[k] = String(v);
    try { localStorage.setItem(k, String(v)); } catch { /* ignore */ }
  },
};

/* ── tiny local helpers (app.js does not export el; implement here, not in base.css) ── */

function el(tag, attrs) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const k of Object.keys(attrs)) {
      const v = attrs[k];
      if (v == null) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "html") node.innerHTML = v;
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

function namedEffort(model, provider) {
  if (provider !== "agy" && provider !== "muse") return null;
  const hit = NAMED_EFFORT.exec(model || "");
  return hit ? hit[1] : null;
}

/** Worker CLIs agy/muse store base model names with no effort suffix; claude/codex/custom ids stay as-is. */
function baseModel(model, provider) {
  const raw = String(model || "").trim();
  if (provider !== "agy" && provider !== "muse") return raw;
  return raw.replace(NAMED_EFFORT, "") || raw;
}

function normaliseEntryList(list) {
  const out = [];
  const seen = new Set();
  for (const m of list || []) {
    if (!m) continue;
    const provider = m.provider || "a";
    const model = baseModel(m.model, provider);
    if (!model) continue;
    const key = provider + "/" + model;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({ provider, model });
  }
  return out;
}

const cloneName = (n) => Object.assign({}, n);
const cloneCard = (c) => ({
  title: c.title,
  description: c.description,
  names: (c.names || []).map(cloneName),
  models: normaliseEntryList(c.models),
});

function pinnedOf(p) {
  return {
    jev: Boolean(p && p.pinned && p.pinned.jev),
    default_job: (p && p.pinned && p.pinned.default_job) || null,
    default_boss: (p && p.pinned && p.pinned.default_boss) || null,
    cards: ((p && p.pinned && p.pinned.cards) || []).map(cloneCard),
  };
}

const PROV_COLORS = { agy: "#0ea5e9", muse: "#8b5cf6", claude: "#d97706", codex: "#10a37f", cc: "#d97706", cx: "#10a37f" };
const PROV_PALETTE = ["#10b981", "#f43f5e", "#6366f1", "#14b8a6", "#ec4899", "#84cc16", "#06b6d4", "#f97316"];

/** Resolve display/color provider key: native CLI name, or 9router subgroup prefix when routed via 'a'. */
function colorProvider(provider, model, subgroup) {
  const p = String(provider || "a");
  if (p !== "a") return p;
  if (subgroup) return String(subgroup);
  const m = String(model || "");
  const slash = m.indexOf("/");
  return slash > 0 ? m.slice(0, slash) : "a";
}

function providerColor(provider) {
  const p = String(provider || "a");
  if (PROV_COLORS[p]) return PROV_COLORS[p];
  let h = 0;
  for (let i = 0; i < p.length; i++) h = (h * 31 + p.charCodeAt(i)) >>> 0;
  return PROV_PALETTE[h % PROV_PALETTE.length];
}

/** Left color strip on a model row + returns the node. */
function tint(node, provider) {
  node.setAttribute("style", "--prov-color: " + providerColor(provider));
  node.className += " t-prov-strip";
  return node;
}

const provBadge = (provider) => el("span", { class: "t-prov-badge", text: provider || "a" });

function cliPathsOf(p) {
  const c = (p && p.cli_paths) || {};
  return { pi: String(c.pi || ""), maki: String(c.maki || "") };
}

function defaultCliOf(obj) {
  return obj && DEFAULT_CLIS.includes(obj.default_cli) ? obj.default_cli : DEFAULT_SWARM_CLI;
}

function fastEffortOf(p) {
  const e = p && p.fast_effort;
  return FAST_EFFORTS.indexOf(e) >= 0 ? e : DEFAULT_FAST_EFFORT;
}

function enabledOf(p) {
  const raw = p && Array.isArray(p.enabled) ? p.enabled : DEFAULT_ENABLED;
  const out = MODES.filter((m) => raw.indexOf(m) >= 0);
  if (out.indexOf("pinned") < 0) out.push("pinned");
  return out;
}

function cloneAll(p) {
  return {
    fast: normaliseEntryList(p && p.fast),
    fast_effort: fastEffortOf(p),
    default_cli: defaultCliOf(p),
    cli_paths: cliPathsOf(p),
    enabled: enabledOf(p),
    pinned: pinnedOf(p),
  };
}

function savedFrom(d) {
  return {
    fast: normaliseEntryList(d && d.fast),
    fast_effort: fastEffortOf(d),
    default_cli: defaultCliOf(d),
    cli_paths: cliPathsOf(d),
    resolved_cli_paths: d?.resolved_cli_paths || {},
    enabled: enabledOf(d),
    pinned: pinnedOf(d),
    pi_found: d?.pi_found,
    maki_found: d?.maki_found,
    hash: d && d.hash,
    defaults_available: !d || d.defaults_available !== false,
  };
}

/** Editor draft -> save body. Base names everywhere, no per-entry effort or weight keys. */
function poolPayload(list) {
  return (list || []).map((m) => {
    const provider = m.provider || "a";
    return { provider, model: baseModel(m.model, provider) };
  });
}

function pinnedPayload(p) {
  return {
    jev: Boolean(p.jev),
    default_job: p.default_job || null,
    default_boss: p.default_boss || null,
    cards: (p.cards || []).map((c) => {
      const out = {
        names: (c.names || []).map(cloneName),
        models: (c.models || []).map((m) => {
          const provider = m.provider || "a";
          return { provider, model: baseModel(m.model, provider) };
        }),
      };
      if (c.title) out.title = c.title;
      if (c.description) out.description = c.description;
      return out;
    }),
  };
}

/** Pool entry identity: (provider, baseModel) — variants of the same base are the same entry. */
function sameEntry(a, b) {
  const pa = (a && a.provider) || "a", pb = (b && b.provider) || "a";
  return pa === pb && baseModel(a && a.model, pa) === baseModel(b && b.model, pb);
}
const entryKey = (m) => {
  const p = (m && m.provider) || "a";
  return p + "/" + baseModel(m && m.model, p);
};
const bareModel = (m) => String(m || "").slice(String(m || "").indexOf("/") + 1);
const defaultProvider = (m) => (m.pool_provider || m.provider || "a");

function sortTiers(tiers) {
  return [...tiers].sort((a, b) => {
    const ia = TIER_ORDER.indexOf(a), ib = TIER_ORDER.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
  });
}

/** Extract agy tier availability from the loaded catalog (`agy models`). */
function agyTierInfo() {
  const byBase = new Map();
  if (!catalog) return { available: false, byBase };
  const hasAgyErr = (catalog.cli_errors || []).some((e) => /^agy:/i.test(String(e)));
  let sawTieredAgy = false;
  const rows = (catalog.clis || []).concat((catalog.swarm || []).filter((m) => defaultProvider(m) === "agy"));
  for (const m of rows) {
    const prov = defaultProvider(m);
    if (prov !== "agy") continue;
    const eff = namedEffort(m.model, "agy");
    const base = baseModel(m.model, "agy");
    if (!base) continue;
    if (!byBase.has(base)) byBase.set(base, new Set());
    if (eff) {
      byBase.get(base).add(eff);
      sawTieredAgy = true;
    }
  }
  return { available: !hasAgyErr && sawTieredAgy, byBase };
}

function agyTiersFor(base) {
  const info = agyTierInfo();
  const set = info.byBase.get(baseModel(base, "agy"));
  return set ? sortTiers(set) : [];
}

/** Missing agy tier error for one fast row (`agy has no <base>-<effort>`), or null. */
function fastRowTierError(m) {
  if (!draft || !m || (m.provider || "a") !== "agy") return null;
  const info = agyTierInfo();
  if (!info.available) return null;
  const eff = fastEffortOf(draft);
  const base = baseModel(m.model, "agy");
  const tiers = info.byBase.get(base);
  if (tiers && tiers.has(eff)) return null;
  return "agy has no " + base + "-" + eff;
}

function missingFastTierModels() {
  if (!draft) return [];
  const out = [];
  for (const m of draft.fast || []) {
    const err = fastRowTierError(m);
    if (err) out.push({ model: baseModel(m.model, m.provider || "a"), err });
  }
  return out;
}

function fastTierSummaryText() {
  const missing = missingFastTierModels();
  if (!missing.length) return "";
  const eff = fastEffortOf(draft);
  return missing.length + " model" + (missing.length === 1 ? " has" : "s have") + " no " + eff + " tier";
}

function setInlineNotice(scope, kind, text) {
  if (!text) inlineNotices.delete(scope);
  else inlineNotices.set(scope, { kind: kind || "warn", text });
}

/** Job-name rule (server.py PINNED_JOB_RE, 1-32 chars). Returns a fix-it message or null. */
function jobNameError(name) {
  if (!name) return "Enter a job name.";
  if (name.length > JOB_MAX) return "Use at most " + JOB_MAX + " characters (now " + name.length + ").";
  if (!JOB_RE.test(name)) {
    if (/[A-Z]/.test(name)) return "Use lowercase letters only.";
    if (!/^[a-z0-9]/.test(name)) return "Start with a lowercase letter or a digit.";
    return "Use only lowercase letters, digits, - and _.";
  }
  return null;
}

/** How the history and the errors name a card: its title, else its first job name, else its place. */
function cardLabel(card, index) {
  const title = String((card && card.title) || "").trim();
  if (title) return title;
  const first = card && card.names && card.names[0] && card.names[0].name;
  return String(first || "").trim() || ("card " + (index + 1));
}

/** Unique labels per card mirroring server.py `_card_labels` (`rca`, `rca (2)`). */
function cardLabels(cards) {
  const used = new Set();
  return (cards || []).map((card, i) => {
    const base = cardLabel(card, i);
    let label = base;
    if (used.has(label)) {
      let n = 2;
      while (used.has(base + " (" + n + ")")) n++;
      label = base + " (" + n + ")";
    }
    used.add(label);
    return label;
  });
}

function allNames(p) {
  const out = [];
  for (const c of (p && p.cards) || []) for (const n of c.names || []) out.push(n.name);
  return out;
}

function nameOwners(p) {
  const map = new Map();
  ((p && p.cards) || []).forEach((c, i) => {
    for (const n of c.names || []) map.set(n.name, { card: i, label: cardLabel(c, i) });
  });
  return map;
}

/* ── dirty / diff / validation (mirror of server.py validate_pools + _pool_diff) ── */

function isDirty(count = poolDiff(saved, draft).length) {
  return Boolean(saved && draft && (conflict || count > 0));
}

function poolDiff(a, b) {
  if (!a || !b) return [];
  const out = [];
  if ((a.enabled || []).join(",") !== (b.enabled || []).join(",")) {
    out.push({
      cls: "mod",
      text: "modes: enabled " + ((a.enabled || []).join(", ") || "none") + " -> " + ((b.enabled || []).join(", ") || "none"),
    });
  }
  if (defaultCliOf(a) !== defaultCliOf(b)) {
    out.push({ cls: "mod", text: "default CLI: " + defaultCliOf(a) + " → " + defaultCliOf(b) });
  }
  const ca = cliPathsOf(a), cb = cliPathsOf(b);
  for (const k of ["pi", "maki"]) {
    if (ca[k] !== cb[k]) out.push({ cls: "mod", text: k + " binary path: " + (ca[k] || "auto") + " → " + (cb[k] || "auto") });
  }
  const effA = fastEffortOf(a), effB = fastEffortOf(b);
  if (effA !== effB) {
    out.push({ cls: "mod", text: "fast: effort " + effA + " -> " + effB });
  }
  const A = Object.fromEntries((a.fast || []).map((m) => [entryKey(m), m]));
  const B = Object.fromEntries((b.fast || []).map((m) => [entryKey(m), m]));
  for (const k in B) if (!(k in A)) out.push({ cls: "add", text: "fast: + " + k });
  for (const k in A) if (!(k in B)) out.push({ cls: "del", text: "fast: - " + k });
  const before = Object.keys(A).filter((k) => k in B);
  const after = Object.keys(B).filter((k) => k in A);
  if (before.join("\n") !== after.join("\n")) out.push({ cls: "mod", text: "fast: reordered" });
  return out.concat(pinnedDiff(a.pinned, b.pinned));
}

/** before index -> after index: shared job names first (a title is display-only), then the same label. */
function matchCards(bc, ac, bl, al) {
  const pairs = new Map();
  const usedB = new Set();
  const namesOf = (c) => new Set((c.names || []).map((n) => n.name));
  const bn = bc.map(namesOf), an = ac.map(namesOf);
  for (let ai = 0; ai < ac.length; ai++) {
    let best = -1, bestN = 0;
    for (let bi = 0; bi < bc.length; bi++) {
      if (usedB.has(bi)) continue;
      let shared = 0;
      for (const n of an[ai]) if (bn[bi].has(n)) shared++;
      if (shared > bestN) { best = bi; bestN = shared; }
    }
    if (best >= 0 && bestN) { pairs.set(best, ai); usedB.add(best); }
  }
  const takenA = new Set(pairs.values());
  for (let ai = 0; ai < ac.length; ai++) {
    if (takenA.has(ai)) continue;
    for (let bi = 0; bi < bc.length; bi++) {
      if (usedB.has(bi) || bl[bi] !== al[ai]) continue;
      pairs.set(bi, ai); usedB.add(bi); takenA.add(ai);
      break;
    }
  }
  return pairs;
}

/** Same lines as server.py _pinned_diff; a card rename reads as "- card old" + "+ card new". */
function pinnedDiff(A, B) {
  const out = [];
  const before = A || { jev: false, default_job: null, default_boss: null, cards: [] };
  const after = B || { jev: false, default_job: null, default_boss: null, cards: [] };
  const bc = before.cards || [], ac = after.cards || [];
  const bl = cardLabels(bc), al = cardLabels(ac);
  if (Boolean(before.jev) !== Boolean(after.jev)) {
    out.push({ cls: "mod", text: "pinned: jev " + (before.jev ? "on" : "off") + " -> " + (after.jev ? "on" : "off") });
  }
  if ((before.default_job || null) !== (after.default_job || null)) {
    out.push({ cls: "mod", text: "pinned: default job " + (before.default_job || "none") + " -> " + (after.default_job || "none") });
  }
  if ((before.default_boss || null) !== (after.default_boss || null)) {
    out.push({ cls: "mod", text: "pinned: default boss " + (before.default_boss || "none") + " -> " + (after.default_boss || "none") });
  }

  const pairs = matchCards(bc, ac, bl, al);
  const inv = new Map();
  pairs.forEach((ai, bi) => inv.set(ai, bi));
  for (let bi = 0; bi < bc.length; bi++) if (!pairs.has(bi)) out.push({ cls: "del", text: "pinned: - card " + bl[bi] });

  const bn = new Map(), an = new Map();
  bc.forEach((c, i) => (c.names || []).forEach((n) => bn.set(n.name, i)));
  ac.forEach((c, i) => (c.names || []).forEach((n) => an.set(n.name, i)));
  const moved = [...bn.keys()].filter((n) => an.has(n) && pairs.get(bn.get(n)) !== an.get(n));
  moved.sort((x, y) => (bn.get(x) - bn.get(y)) || String(x).localeCompare(String(y)));
  for (const n of moved) out.push({ cls: "mod", text: "pinned: name " + n + " moved " + bl[bn.get(n)] + " -> " + al[an.get(n)] });

  for (let ai = 0; ai < ac.length; ai++) {
    const label = al[ai];
    if (!inv.has(ai)) {
      out.push({ cls: "add", text: "pinned: + card " + label });
      for (const n of ac[ai].names || []) out.push({ cls: "add", text: "pinned/" + label + ": + name " + n.name });
      for (const m of ac[ai].models || []) out.push({ cls: "add", text: "pinned/" + label + ": + " + entryKey(m) });
      continue;
    }
    const bi = inv.get(ai), old = bl[bi];
    if (old !== label) {
      out.push({ cls: "del", text: "pinned: - card " + old });
      out.push({ cls: "add", text: "pinned: + card " + label });
    }
    const bNames = (bc[bi].names || []).map((n) => n.name), aNames = (ac[ai].names || []).map((n) => n.name);
    for (const n of bNames) if (aNames.indexOf(n) < 0 && moved.indexOf(n) < 0) out.push({ cls: "del", text: "pinned/" + label + ": - name " + n });
    for (const n of aNames) if (bNames.indexOf(n) < 0 && moved.indexOf(n) < 0) out.push({ cls: "add", text: "pinned/" + label + ": + name " + n });

    const bm = new Map((bc[bi].models || []).map((m) => [entryKey(m), m]));
    const am = new Map((ac[ai].models || []).map((m) => [entryKey(m), m]));
    for (const k of am.keys()) if (!bm.has(k)) out.push({ cls: "add", text: "pinned/" + label + ": + " + k });
    for (const k of bm.keys()) if (!am.has(k)) out.push({ cls: "del", text: "pinned/" + label + ": - " + k });
    const kb = [...bm.keys()].filter((k) => am.has(k)).join("\n");
    const ka = [...am.keys()].filter((k) => bm.has(k)).join("\n");
    if (kb !== ka) out.push({ cls: "mod", text: "pinned/" + label + ": reordered" });
  }
  return out;
}

/** Local pre-check matching dashboard/server.py validate_pools + validate_pinned_cards + agy tier check. */
function validateDraft() {
  const errs = new Map();
  if (!draft) return errs;
  for (const name of POOLS) {
    const list = draft[name] || [];
    if (!list.length) {
      errs.set(name + ":", name + ": needs at least one model");
      continue;
    }
    const seen = new Set();
    for (const e of list) {
      const provider = String((e && e.provider) || "a");
      const model = baseModel((e && e.model) || "", provider);
      const key = name + ":" + provider + "/" + model;
      if (!model) errs.set(key, name + ": empty model name");
      else if (seen.has(provider + "/" + model)) errs.set(key, name + ": " + model + " listed twice");
      else {
        seen.add(provider + "/" + model);
        if (name === "fast") {
          const tierErr = fastRowTierError({ provider, model });
          if (tierErr) errs.set(key, tierErr);
        }
      }
    }
  }
  const taken = new Map(); // job name -> label of the card that already has it
  let total = 0;
  const labels = cardLabels(draft.pinned.cards || []);
  (draft.pinned.cards || []).forEach((card, i) => {
    const label = labels[i];
    const ckey = "card:" + i + ":";
    if (card.title && card.title.length > TITLE_MAX) {
      errs.set(ckey + "title", "pinned/" + label + ": title must be at most " + TITLE_MAX + " characters");
    }
    if (card.description && card.description.length > DESC_MAX) {
      errs.set(ckey + "description", "pinned/" + label + ": description must be at most " + DESC_MAX + " characters");
    }
    for (const n of card.names || []) {
      const rule = jobNameError(n.name);
      if (rule) errs.set(ckey + "name:" + n.name, "pinned: " + rule);
      else if (taken.has(n.name)) errs.set(ckey + "name:" + n.name, 'pinned: name "' + n.name + '" is already in card "' + taken.get(n.name) + '" (also in card "' + label + '")');
      if (n.description && n.description.length > DESC_MAX) {
        errs.set(ckey + "desc:" + n.name, 'pinned/' + label + ': name "' + n.name + '" description must be at most ' + DESC_MAX + " characters");
      }
      if (!taken.has(n.name)) taken.set(n.name, label);
      total++;
    }
    const seen = new Set();
    for (const m of card.models || []) {
      const provider = String(m.provider || "a");
      const model = baseModel(m.model || "", provider);
      const key = ckey + entryKey(m);
      if (!model) errs.set(key, "pinned/" + label + ": empty model name");
      else if (seen.has(entryKey(m))) errs.set(key, "pinned/" + label + ": " + model + " listed twice");
      else seen.add(entryKey(m));
    }
  });
  if (total > NAMES_CAP) errs.set("pinned:", "pinned: at most " + NAMES_CAP + " job names in total (got " + total + ")");
  const d = draft.pinned.default_job;
  if (d && !taken.has(d)) errs.set("pinned:default", 'pinned: default job "' + d + '" is not a job name in any card');
  const db = draft.pinned.default_boss;
  if (db && labels.indexOf(db) < 0) errs.set("pinned:default-boss", 'pinned: default boss "' + db + '" is not a card in pinned');
  return errs;
}

function applyServerErrors(errors) {
  rowErrs = new Map();
  for (const msg of errors || []) {
    const pc = /^pinned\/([^:]+):\s*(.+)$/.exec(msg);
    if (pc) {
      const rest = pc[2];
      const i = (draft.pinned.cards || []).findIndex((c, idx) => cardLabel(c, idx) === pc[1]);
      const card = i >= 0 ? draft.pinned.cards[i] : null;
      const hitM = card && (card.models || []).find((m) => rest.startsWith(m.model + " ") || rest === m.model);
      const hitN = card && (card.names || []).find((n) => rest.indexOf('"' + n.name + '"') >= 0);
      rowErrs.set("card:" + (i >= 0 ? i : "?") + ":" + (hitM ? entryKey(hitM) : hitN ? "name:" + hitN.name : ""), msg);
      continue;
    }
    const pn = /^pinned: name "(.*)"/.exec(msg);
    if (pn) {
      const o = nameOwners(draft.pinned).get(pn[1]);
      rowErrs.set("card:" + (o ? o.card : "?") + ":name:" + pn[1], msg);
      continue;
    }
    if (/^pinned: default job/.test(msg)) { rowErrs.set("pinned:default", msg); continue; }
    if (/^pinned: default boss/.test(msg)) { rowErrs.set("pinned:default-boss", msg); continue; }
    if (/^pinned:/.test(msg)) { rowErrs.set("pinned:", msg); continue; }
    const m = /^(fast):\s*(.+)$/.exec(msg);
    if (!m) { rowErrs.set("server", msg); continue; }
    const pool = m[1], rest = m[2];
    const hit = (draft[pool] || []).find((e) =>
      rest.startsWith(e.model + " ") || rest === e.model || rest.startsWith(e.model + ":") || rest.indexOf(" " + e.model + "-") >= 0);
    rowErrs.set(pool + ":" + (hit ? entryKey(hit) : ""), rest);
  }
}

function inPools(entry) {
  if (!draft) return [];
  return POOLS.filter((p) => draft[p].some((m) => sameEntry(m, entry)));
}

/** Labels of the pinned cards that list this (provider, model). */
function inCards(entry) {
  if (!draft) return [];
  return (draft.pinned.cards || [])
    .map((c, i) => ({ c, i }))
    .filter(({ c }) => (c.models || []).some((m) => sameEntry(m, entry)))
    .map(({ c, i }) => cardLabel(c, i));
}

/* ── usage-limit cooldowns (runner benched the model until the provider reset) ── */

const cooldownFor = (m) => cooldowns[entryKey(m)] || null;

function benchedTitle(cd) {
  const parts = [cd.reason || "provider usage limit"];
  if (cd.since) parts.push("since " + new Date(cd.since * 1000).toLocaleString());
  if (cd.pipeline_id) parts.push("pipeline " + cd.pipeline_id);
  if (cd.task_id) parts.push("task " + cd.task_id);
  return parts.join(" · ");
}

async function releaseCooldown(key) {
  try {
    const res = await V2.api.post("/api/pools/cooldown/release", { model: key });
    cooldowns = (res && res.cooldowns) || {};
    await loadConfig(false);
    renderAll();
    if (rootCtx) {
      rootCtx.toast("Released " + key + " — the next pick benches it again until the provider reset", { kind: "ok" });
      rootCtx.announce(key + " released from the usage-limit bench");
    }
  } catch (e) {
    if (rootCtx) rootCtx.toast((e && e.message) || ("Release failed: " + key), { kind: "error" });
  }
}

/* ── data load ── */

async function loadConfig(force, seq = mountSeq) {
  const d = await V2.api.get("/api/pools/config");
  if (seq !== mountSeq) return;
  const dirty = draft && poolDiff(saved, draft).length;
  if (saved && d.hash !== saved.hash && dirty && !force) {
    conflict = true; // someone else saved; keep the draft, warn instead of clobbering
  } else if (!saved || d.hash !== saved.hash || force || !dirty) {
    saved = savedFrom(d);
    if (!dirty || force) { draft = cloneAll(saved); rowErrs = new Map(); inlineNotices = new Map(); }
    conflict = false;
  }
  if (draft && saved && !dirty) draft.pinned.default_boss = saved.pinned.default_boss; // Default Pinned is edited on #/agents
  history = d.history || [];
  cooldowns = d.cooldowns || {};
  return d;
}

async function loadCatalog(force, seq = mountSeq) {
  if (!force && catalog && Date.now() - catalog._at < CATALOG_TTL_MS) return;
  try {
    const data = await V2.api.get("/api/models/catalog");
    if (seq !== mountSeq) return;
    catalog = data;
    catalog._at = Date.now();
  } catch (e) {
    if (seq !== mountSeq) return;
    catalog = { swarm: [], claude: [], clis: [], error: e.message || "catalog unavailable", _at: Date.now() };
  }
}

/* ── actions: fast ── */

function addEntry(entry, target) {
  if (!draft || !entry || POOLS.indexOf(target) < 0) return false;
  const provider = entry.provider || "a";
  const model = baseModel(entry.model, provider);
  if (!model) return false;
  if (draft[target].some((m) => sameEntry(m, { provider, model }))) {
    const msg = model + " is already in this pool";
    setInlineNotice(target, "warn", msg);
    say(msg);
    if (rootCtx) rootCtx.toast(msg, { kind: "warn" });
    return false;
  }
  if (target === "fast") {
    const tierErr = fastRowTierError({ provider, model });
    if (tierErr) {
      setInlineNotice("fast", "error", tierErr);
      say(tierErr);
      if (rootCtx) rootCtx.toast(tierErr, { kind: "error" });
      return false;
    }
  }
  draft[target].push({ provider, model });
  setInlineNotice(target, null, "");
  rowErrs.delete(target + ":" + provider + "/" + model);
  return true;
}

function removeEntry(pool, i) {
  if (!draft || !draft[pool] || !draft[pool][i]) return;
  const m = draft[pool][i];
  draft[pool].splice(i, 1);
  setInlineNotice(pool, null, "");
  rowErrs.delete(pool + ":" + entryKey(m));
}

function moveInPool(pool, from, to) {
  const list = (draft && draft[pool]) || [];
  if (from === to || !list[from] || to < 0 || to >= list.length) return false;
  const [m] = list.splice(from, 1);
  list.splice(to, 0, m);
  say(entryKey(m) + " is now choice " + (to + 1) + " of " + list.length + " in " + pool);
  return true;
}

function setFastEffort(raw) {
  if (!draft || FAST_EFFORTS.indexOf(raw) < 0) return;
  draft.fast_effort = raw;
  setInlineNotice("fast", null, "");
  renderFast();
  renderChanges();
  renderStatus();
}

function setMode(mode, on) {
  if (!draft || MODES.indexOf(mode) < 0) return;
  if (mode === "pinned") {
    renderModes();
    return;
  }
  const cur = enabledOf(draft);
  const next = on ? (cur.indexOf(mode) >= 0 ? cur : cur.concat([mode])) : cur.filter((m) => m !== mode);
  if (next.indexOf("pinned") < 0) next.push("pinned");
  draft.enabled = MODES.filter((m) => next.indexOf(m) >= 0);
  renderModes();
  scheduleChrome();
}

/* ── actions: pinned job cards ── */

const findCard = (i) => (draft && draft.pinned.cards ? draft.pinned.cards[i] || null : null);

function say(text) { if (rootCtx) rootCtx.announce(text); }

function addCard(title) {
  if (!draft) return -1;
  draft.pinned.cards.push({ title: title || "", description: "", names: [], models: [] });
  say("Added card " + (title || "(untitled)") + ". It is empty: add a job name and a model.");
  return draft.pinned.cards.length - 1;
}

function setCardTitle(i, value) {
  const c = findCard(i);
  if (!c) return;
  const oldLabels = cardLabels(draft.pinned.cards || []);
  const wasBoss = draft.pinned.default_boss && draft.pinned.default_boss === oldLabels[i];
  c.title = String(value || "");
  if (wasBoss) {
    const newLabels = cardLabels(draft.pinned.cards || []);
    draft.pinned.default_boss = newLabels[i] || null;
  }
  renderPinnedControls();
  scheduleChrome();
}

function setCardDescription(i, value) {
  const c = findCard(i);
  if (!c) return;
  c.description = String(value || "");
  scheduleChrome();
}

/** Routine, reversible until Save: act now, offer Undo (DESIGN.md §4 safety). */
function deleteCard(i) {
  if (!draft) return;
  const card = findCard(i);
  if (!card) return;
  const label = cardLabel(card, i);
  const prevDefaultJob = draft.pinned.default_job;
  const prevDefaultBoss = draft.pinned.default_boss;
  const names = (card.names || []).length, models = (card.models || []).length;
  const [gone] = draft.pinned.cards.splice(i, 1);
  const d = draft.pinned.default_job;
  if (d && allNames(draft.pinned).indexOf(d) < 0) draft.pinned.default_job = null;
  const db = draft.pinned.default_boss;
  if (db && cardLabels(draft.pinned.cards || []).indexOf(db) < 0) draft.pinned.default_boss = null;
  for (const k of [...rowErrs.keys()]) if (k.indexOf("card:" + i + ":") === 0) rowErrs.delete(k);
  const what = "Deleted card " + label + " — " + names + " name" + (names === 1 ? "" : "s") + ", "
    + models + " model" + (models === 1 ? "" : "s");
  if (rootCtx) {
    rootCtx.toast(what, {
      undo: () => {
        if (!draft) return;
        draft.pinned.cards.splice(Math.min(i, draft.pinned.cards.length), 0, gone);
        if (!draft.pinned.default_job && prevDefaultJob && allNames(draft.pinned).indexOf(prevDefaultJob) >= 0) {
          draft.pinned.default_job = prevDefaultJob;
        }
        if (!draft.pinned.default_boss && prevDefaultBoss && cardLabels(draft.pinned.cards || []).indexOf(prevDefaultBoss) >= 0) {
          draft.pinned.default_boss = prevDefaultBoss;
        }
        pendingFocus = "card:" + i + ":title";
        renderAll();
        say("Restored card " + label);
      },
    });
  }
  say(what + ". Undo is in the notification.");
}

function addName(cardIndex, name) {
  const card = findCard(cardIndex);
  if (!card) return false;
  const owners = nameOwners(draft.pinned);
  if (jobNameError(name) || owners.has(name)) return false;
  card.names.push({ name });
  say("Added job name " + name + " to card " + cardLabel(card, cardIndex));
  return true;
}

function removeName(cardIndex, name) {
  const card = findCard(cardIndex);
  if (!card) return;
  const at = (card.names || []).findIndex((n) => n.name === name);
  if (at < 0) return;
  card.names.splice(at, 1);
  if (draft.pinned.default_job === name) draft.pinned.default_job = null;
  if (expandedName === cardIndex + ":" + name) expandedName = null;
  say("Removed job name " + name);
}

function setNameDescription(cardIndex, name, value) {
  const card = findCard(cardIndex);
  const n = card && (card.names || []).find((x) => x.name === name);
  if (!n) return;
  n.description = String(value || "");
  scheduleChrome();
}

/** Chips drag between cards: a name is unique across every card, so this is always a move. */
function moveName(fromCard, name, toCard) {
  if (fromCard === toCard) return false;
  const a = findCard(fromCard), b = findCard(toCard);
  if (!a || !b) return false;
  const at = (a.names || []).findIndex((n) => n.name === name);
  if (at < 0) return false;
  if ((b.names || []).some((n) => n.name === name)) return false;
  const [n] = a.names.splice(at, 1);
  b.names.push(n);
  if (expandedName === fromCard + ":" + name) expandedName = toCard + ":" + name;
  say("Moved job name " + name + " to card " + cardLabel(b, toCard));
  return true;
}

function addPinnedModel(entry, cardIndex, at) {
  const card = findCard(cardIndex);
  if (!card || !entry || !entry.model) return false;
  const provider = entry.provider || "a";
  const model = baseModel(entry.model, provider);
  if (!model) return false;
  if ((card.models || []).some((m) => sameEntry(m, { model, provider }))) {
    const msg = model + " is already in this card";
    setInlineNotice("card:" + cardIndex, "warn", msg);
    say(msg);
    if (rootCtx) rootCtx.toast(msg, { kind: "warn" });
    return false;
  }
  const item = { provider, model };
  const idx = at == null ? card.models.length : Math.max(0, Math.min(card.models.length, at));
  card.models.splice(idx, 0, item);
  setInlineNotice("card:" + cardIndex, null, "");
  say("Added " + provider + "/" + model + " to " + cardLabel(card, cardIndex) + " at position " + (idx + 1));
  return true;
}

function movePinnedModel(cardIndex, from, to) {
  const card = findCard(cardIndex);
  if (!card || from === to || !card.models[from] || to < 0 || to >= card.models.length) return false;
  const [m] = card.models.splice(from, 1);
  card.models.splice(to, 0, m);
  setInlineNotice("card:" + cardIndex, null, "");
  say(entryKey(m) + " is now at position " + (to + 1) + " of " + card.models.length + " in " + cardLabel(card, cardIndex));
  return true;
}

function removePinnedModel(cardIndex, i) {
  const card = findCard(cardIndex);
  if (!card || !card.models[i]) return;
  const [m] = card.models.splice(i, 1);
  setInlineNotice("card:" + cardIndex, null, "");
  rowErrs.delete("card:" + cardIndex + ":" + entryKey(m));
  say("Removed " + entryKey(m) + " from " + cardLabel(card, cardIndex));
}

function setDefaultJob(name) {
  if (!draft) return;
  draft.pinned.default_job = name || null;
  renderPinnedControls();
  scheduleChrome();
}

function setJev(on) {
  if (!draft) return;
  draft.pinned.jev = Boolean(on);
  renderPinnedControls();
  scheduleChrome();
}

let chromeTimer = null;
function scheduleChrome() {
  clearTimeout(chromeTimer);
  chromeTimer = setTimeout(() => { renderChanges(); renderStatus(); refreshCatalogTags(); }, 200);
}

async function save() {
  if (!draft || !saved || saving || !isDirty() || conflict) return;
  rowErrs = validateDraft();
  if (rowErrs.size) {
    renderAll();
    if (rootCtx) rootCtx.toast(rowErrs.values().next().value, { kind: "error" });
    return;
  }
  saving = true;
  renderStatus();
  try {
    const res = await V2.api.post("/api/pools/save", {
      fast: poolPayload(draft.fast),
      fast_effort: fastEffortOf(draft),
      default_cli: defaultCliOf(draft),
      cli_paths: cliPathsOf(draft),
      enabled: enabledOf(draft),
      pinned: pinnedPayload(draft.pinned),
      base_hash: saved.hash,
    });
    conflict = false;
    rowErrs = new Map();
    inlineNotices = new Map();
    await loadConfig(true);
    renderAll();
    if (rootCtx) {
      const n = ((res && res.changes) || []).length;
      rootCtx.toast(n ? "Saved " + n + " pool change" + (n === 1 ? "" : "s") + " to config/santawork.json" : "Pools saved", { kind: "ok" });
      rootCtx.announce("Pools saved");
    }
  } catch (e) {
    if (e.status === 409) {
      conflict = true;
      if (e.data && e.data.current) saved = savedFrom(e.data.current); // keep the draft — do not clobber
      renderAll();
      if (rootCtx) {
        rootCtx.toast(e.message || "Config changed on disk — reload before saving", { kind: "error" });
        rootCtx.announce("Save blocked: config changed elsewhere");
      }
    } else if (e.data && e.data.errors) {
      applyServerErrors(e.data.errors);
      renderAll();
      if (rootCtx) rootCtx.announce(e.data.errors.join("; "));
    } else if (rootCtx) {
      rootCtx.toast(e.message || "Save failed", { kind: "error" });
    }
  } finally {
    saving = false;
    renderStatus();
  }
}

function discard() {
  if (!saved) return;
  if (conflict) {
    loadConfig(true).then(() => { renderAll(); })
      .catch((e) => { if (rootCtx) rootCtx.toast(e.message, { kind: "error" }); });
    return;
  }
  if (!draft) return;
  const before = cloneAll(draft);
  draft = cloneAll(saved);
  rowErrs = new Map();
  inlineNotices = new Map();
  expandedName = null;
  renderAll();
  if (rootCtx) {
    rootCtx.toast("Reverted to the last saved pools", {
      undo: () => { draft = before; renderAll(); if (rootCtx) rootCtx.announce("Unsaved pool edits restored"); },
    });
  }
}

async function resetDefault() {
  if (!saved) return;
  const ok = await (rootCtx ? rootCtx.confirm({
    title: "Replace pools with defaults?",
    body: "Writes config/santawork-default.json (fast, fast effort, the mode ticks and the pinned cards) into config/santawork.json. Your current draft and any unsaved edits are replaced.",
    confirmLabel: "Replace pools with defaults",
    cancelLabel: "Keep current",
    danger: true,
  }) : false);
  if (!ok) return;
  try {
    const res = await V2.api.post("/api/pools/reset", { base_hash: saved.hash });
    conflict = false;
    rowErrs = new Map();
    inlineNotices = new Map();
    await loadConfig(true);
    renderAll();
    if (rootCtx) {
      const n = ((res && res.changes) || []).length;
      rootCtx.toast(n ? "Default pools applied (" + n + " change" + (n === 1 ? "" : "s") + ")" : "Default pools applied", { kind: "ok" });
    }
  } catch (e) {
    if (e.status === 409) {
      conflict = true;
      if (e.data && e.data.current) saved = savedFrom(e.data.current);
      renderAll();
      if (rootCtx) rootCtx.toast(e.message || "Config changed on disk", { kind: "error" });
    } else if (rootCtx) {
      rootCtx.toast(e.message || ((e.data && e.data.errors) || []).join("; ") || "Reset failed", { kind: "error" });
    }
  }
}

/* ── render: catalog ── */

function currentQuery() {
  const search = document.getElementById("page-search");
  if (search && search.value != null) return search.value.trim().toLowerCase();
  return ((rootCtx && rootCtx.params && rootCtx.params.q) || "").trim().toLowerCase();
}

/** Collapse agy/muse tier variants of one base model into a single catalog row (`<base>  low · medium · high`). */
function collapseCliCatalog(items) {
  const byKey = new Map();
  for (const m of items || []) {
    if (!m || !m.model) continue;
    const provider = defaultProvider(m);
    if (!WORKER_CLIS.has(provider)) {
      byKey.set((m.id || (provider + "/" + m.model)), Object.assign({}, m));
      continue;
    }
    const base = baseModel(m.model, provider);
    if (!base) continue;
    const key = provider + "/" + base;
    const eff = namedEffort(m.model, provider);
    const cleanLabel = String(m.label || base).replace(/\s*\((?:minimal|low|medium|high|xhigh|max)\)\s*$/i, "").trim();
    if (!byKey.has(key)) {
      byKey.set(key, {
        id: key,
        provider,
        pool_provider: provider,
        model: base,
        label: cleanLabel || base,
        usable: m.usable !== false,
        tiers: eff ? [eff] : [],
      });
    } else {
      const cur = byKey.get(key);
      if (m.usable === false) cur.usable = false;
      if (eff && cur.tiers.indexOf(eff) < 0) cur.tiers.push(eff);
    }
  }
  const out = [...byKey.values()];
  for (const item of out) {
    if (item.tiers) item.tiers = sortTiers(item.tiers);
  }
  return out.sort((a, b) => String(a.id).localeCompare(String(b.id)));
}

const catalogKey = (m) => defaultProvider(m) + "/" + baseModel(m.model, defaultProvider(m));

function catalogRows() {
  const byKey = new Map();
  const swarm = catalog?.swarm || [];
  const cliRows = (catalog?.clis || []).concat(swarm.filter((m) => WORKER_CLIS.has(defaultProvider(m))));
  const swarmRaw = swarm.filter((m) => !WORKER_CLIS.has(defaultProvider(m)));
  for (const m of collapseCliCatalog(cliRows).concat(swarmRaw, catalog?.claude || [])) {
    if (!m || !m.model) continue;
    const key = catalogKey(m);
    if (!byKey.has(key)) byKey.set(key, { ...m });
    else if (m.usable === false) byKey.get(key).usable = false;
  }
  return byKey;
}

function catalogMatches(m, q) {
  return !q || [m.id, m.model, m.label, defaultProvider(m), (m.tiers || []).join(" ")]
    .join(" ").toLowerCase().includes(q);
}

function renderCatalog() {
  if (!catalogBox) return;
  catalogBox.textContent = "";
  if (!catalog) {
    catalogBox.append(el("p", { class: "caption", text: "Loading catalog…" }));
    return;
  }
  const q = currentQuery();
  const match = (m) => catalogMatches(m, q);

  if (catalog.error) {
    catalogBox.append(el("div", { class: "t-pool-cat-err", role: "status" }, V2.ui.status("warn", "9router: " + catalog.error)));
  }
  for (const e of catalog.cli_errors || []) {
    catalogBox.append(el("div", { class: "t-pool-cat-err", role: "status" }, V2.ui.status("warn", e)));
  }

  // One identity across sources and memberships; retain catalog labels, tiers and explicit denials.
  const byKey = catalogRows();
  const placed = draft ? POOLS.flatMap((p) => draft[p]).concat(draft.pinned.cards.flatMap((c) => c.models || [])) : [];
  const pooled = new Set();
  for (const m of placed) {
    const key = catalogKey(m);
    pooled.add(key);
    // A model missing from the catalog must never vanish from the editor.
    if (!byKey.has(key)) {
      const provider = defaultProvider(m), model = baseModel(m.model, provider);
      byKey.set(key, { id: key, provider, pool_provider: provider, model, label: model });
    }
  }
  const all = [...byKey.values()];
  const visible = all.filter(match);
  const workers = visible.filter(catalogUsable);
  const boss = visible.filter((m) => !catalogUsable(m));
  const catalogName = (m) => baseModel(m.model, defaultProvider(m));
  const inPool = [...pooled]
    .map((key) => byKey.get(key))
    .filter((m) => catalogUsable(m) && match(m))
    .sort((a, b) => catalogName(a).localeCompare(catalogName(b), "en", { sensitivity: "base" })
      || catalogName(a).localeCompare(catalogName(b), "en")
      || defaultProvider(a).localeCompare(defaultProvider(b), "en"));
  const available = workers.filter((m) => !pooled.has(catalogKey(m)));
  const sections = [];
  if (inPool.length) sections.push({ title: "In a pool · " + inPool.length, items: inPool });
  const cliGroups = {};
  for (const m of available.filter((m) => WORKER_CLIS.has(defaultProvider(m)))) {
    const g = defaultProvider(m);
    (cliGroups[g] = cliGroups[g] || []).push(m);
  }
  for (const g of Object.keys(cliGroups).sort()) {
    const label = CLI_GROUP_LABELS[g] || g;
    sections.push({ title: label + " (own CLI · " + cliGroups[g].length + ")", items: cliGroups[g] });
  }
  const swarmA = available.filter((m) => !WORKER_CLIS.has(defaultProvider(m)) && defaultProvider(m) === "a");
  if (swarmA.length) {
    const subgroups = {};
    for (const m of swarmA) {
      const subgroup = String(m.subgroup || "");
      (subgroups[subgroup] = subgroups[subgroup] || []).push(m);
    }
    const group = el("section", { class: "t-pool-cat-provider", role: "group", "aria-label": "a · " + swarmA.length });
    group.append(el("h3", { class: "t-pool-cat-group", text: "a · " + swarmA.length }));
    const keys = Object.keys(subgroups).sort((a, b) => a === b ? 0 : a === "" ? -1 : b === "" ? 1 : a.localeCompare(b));
    for (const key of keys) {
      const label = key || "direct";
      const items = subgroups[key];
      const subgroup = el("section", { class: "t-pool-cat-subgroup-wrap", role: "group", "aria-label": label + " · " + items.length });
      subgroup.append(el("h4", { class: "t-pool-cat-subgroup", text: label + " · " + items.length }));
      for (const m of items) subgroup.append(catalogItem(m, key));
      group.append(subgroup);
    }
    sections.push({ node: group, items: swarmA });
  }
  const extraProviders = new Map();
  for (const m of available.filter((m) => !WORKER_CLIS.has(defaultProvider(m)) && defaultProvider(m) !== "a")) {
    const p = defaultProvider(m);
    if (!extraProviders.has(p)) extraProviders.set(p, []);
    extraProviders.get(p).push(m);
  }
  for (const [provider, items] of [...extraProviders].sort(([a], [b]) => a.localeCompare(b))) {
    sections.push({ title: provider + " · " + items.length, items });
  }
  if (boss.length) sections.push({ title: "Boss only · " + boss.length + " (not a swarm worker)", items: boss });

  if (!sections.length) {
    catalogBox.append(el("div", { class: "v2-empty", role: "status" },
      el("div", { class: "v2-empty-title", text: q ? "No models match “" + q + "”" : "Catalog is empty" }),
      q ? el("p", { class: "v2-empty-body", text: "Clear the page filter to see every model." }) : null,
      q ? el("button", {
        class: "btn", text: "Clear filter",
        onclick: () => {
          const s = document.getElementById("page-search");
          if (s) { s.value = ""; s.dispatchEvent(new Event("input", { bubbles: true })); }
        },
      }) : null));
  }

  for (const sec of sections) {
    if (sec.node) { catalogBox.append(sec.node); continue; }
    const group = el("section", { class: "t-pool-cat-section", role: "group", "aria-label": sec.title },
      el("h3", { class: "t-pool-cat-group", text: sec.title }));
    for (const m of sec.items) group.append(catalogItem(m));
    catalogBox.append(group);
  }

  if (countEl) {
    const usableCount = all.filter(catalogUsable).length;
    const bossCount = all.length - usableCount;
    countEl.textContent = (q ? visible.length + " shown · " : "") + all.length + " models · "
      + usableCount + " swarm workers"
      + (bossCount ? " · " + bossCount + " boss only" : "")
      + (q ? " · filter “" + q + "”" : "");
  }
}

/** Keyboard path to every target: fast, then each job card. */
function addMenuItems(model, provider) {
  const base = baseModel(model, provider);
  const items = [
    { label: "Add to fast", onSelect: () => { addEntry({ model: base, provider }, "fast"); renderAll(); } },
  ];
  const cards = ((draft && draft.pinned.cards) || []).map((c, i) => ({ label: cardLabel(c, i), i }));
  if (cards.length) items.push({ sep: true });
  for (const c of cards) {
    const has = inCards({ model: base, provider }).indexOf(c.label) >= 0;
    items.push({
      label: "Add to " + c.label + " (pinned)" + (has ? " · already there" : ""),
      onSelect: () => { addPinnedModel({ model: base, provider }, c.i); renderAll(); },
    });
  }
  return items;
}

function catalogUsable(m) {
  return m.usable !== false;
}

function catalogItem(m, subgroup) {
  const provider = defaultProvider(m);
  const model = baseModel(m.model, provider);
  const provKey = colorProvider(provider, model, subgroup || m.subgroup);
  const usable = catalogUsable(m);
  const used = inPools({ model, provider });
  const cards = inCards({ model, provider });
  const tiers = m.tiers && m.tiers.length ? m.tiers : (provider === "agy" ? agyTiersFor(model) : []);
  const title = (m.label && m.label !== model ? m.id + " — " + m.label : m.id)
    + (tiers.length ? " (" + tiers.join(" · ") + ")" : "")
    + (usable ? "" : " — not a swarm worker");
  const displayModel = subgroup ? String(m.id || model).slice(String(m.id || model).indexOf("/") + 1) : model;
  const row = el("div", {
    class: "t-pool-cat-item" + (usable ? "" : " denied"),
    "data-model": model,
    "data-provider": provider,
    draggable: usable ? "true" : null,
    title,
  },
    el("span", { class: "t-pool-cat-name mono", text: displayModel }),
    tiers.length ? el("span", { class: "t-pool-cat-tiers caption mono", text: tiers.join(" · ") }) : null,
    provBadge(provKey));
  tint(row, provKey);
  for (const p of used) row.append(el("span", { class: "t-pool-tag", text: p }));
  if (cards.length) {
    row.append(el("span", {
      class: "t-pool-tag",
      title: "pinned in " + cards.join(", "),
      text: cards.length === 1 ? "pinned" : "pinned " + cards.length,
    }));
  }
  if (provider === "muse") row.append(el("span", { class: "t-pool-tag muse", text: MUSE_BADGE }));
  if (!usable) row.append(el("span", { class: "t-pool-tag no", text: "boss only" }));
  if (usable) {
    row.addEventListener("dragstart", (ev) => {
      ev.dataTransfer.setData("text/plain", JSON.stringify({ src: "catalog", model, provider }));
      ev.dataTransfer.effectAllowed = "copyMove";
    });
    const addBtn = el("button", {
      class: "btn ghost sm t-pool-cat-add",
      "aria-label": "Add " + model + " to a pool",
      "aria-haspopup": "menu",
      text: "Add",
      onclick: (ev) => { ev.stopPropagation(); V2.ui.menu(addBtn, addMenuItems(model, provider)); },
    });
    row.append(addBtn);
  }
  return row;
}

function refreshCatalogTags() {
  renderCatalog(); // cheap: re-render so in-pool tags track the draft
}

/* ── render: mode ticks ── */

function renderModes() {
  const on = new Set(enabledOf(draft));
  for (const mode of MODES) {
    const box = modeTicks[mode];
    if (!box) continue;
    const isPinned = mode === "pinned";
    const active = isPinned || on.has(mode);
    box.checked = active;
    box.disabled = isPinned;
    if (isPinned) {
      box.setAttribute("aria-disabled", "true");
      box.title = "Pinned pool is always enabled";
    } else {
      box.removeAttribute("aria-disabled");
      box.removeAttribute("title");
    }
    const col = box.closest && box.closest(".t-pool-col");
    if (col && col.classList) {
      col.classList.toggle("is-off", !active);
      const head = col.querySelector(".t-pool-head");
      let tag = head && head.querySelector(".t-pool-off-tag");
      if (!active) {
        if (!tag && head) { tag = el("span", { class: "t-pool-off-tag caption", text: "Off" }); head.append(tag); }
      } else if (tag) tag.remove();
    }
  }
  if (modeReason) {
    modeReason.hidden = true;
    modeReason.textContent = "";
  }
}

/* ── render: fast ── */

function renderPools() {
  renderFast();
  renderPinned();
  renderPoolNotices();
  renderBenchedNote();
}

function renderFastHeaderControls() {
  const eff = fastEffortOf(draft);
  if (fastEffortSel && fastEffortSel.value !== eff) {
    fastEffortSel.value = eff;
  }
  if (!fastTierNote) return;
  fastTierNote.textContent = "";
  const info = agyTierInfo();
  if (!info.available) {
    fastTierNote.hidden = false;
    fastTierNote.className = "caption t-pool-tier-note is-muted";
    fastTierNote.textContent = AGY_UNAVAILABLE_NOTE;
    return;
  }
  const summary = fastTierSummaryText();
  if (summary) {
    fastTierNote.hidden = false;
    fastTierNote.className = "caption t-pool-tier-note t-pool-head-err is-err";
    fastTierNote.append(V2.ui.status("error", summary));
  } else {
    fastTierNote.hidden = true;
    fastTierNote.className = "caption t-pool-tier-note";
  }
}

function renderFast() {
  renderFastHeaderControls();
  if (!fastBox) return;
  const list = (draft && draft.fast) || [];
  const notice = inlineNotices.get("fast");
  const shape = defaultCliOf(draft) + "||" + list.map(entryKey).join("\n")
    + "||" + fastEffortOf(draft) + "||" + fastTierSummaryText() + "||" + (notice ? notice.text : "");
  if (fastBox.dataset.shape !== shape) {
    fastBox.dataset.shape = shape;
    fastBox.textContent = "";
    if (notice) {
      fastBox.append(el("div", { class: "t-pool-refusal", role: "alert" }, V2.ui.status(notice.kind, notice.text)));
    }
    if (!list.length) {
      fastBox.append(el("div", { class: "v2-empty", role: "status" },
        el("div", { class: "v2-empty-title", text: "No models" }),
        el("p", { class: "v2-empty-body", text: "Use + Add model to add the first model." })));
      return;
    }
    list.forEach((m, i) => fastBox.append(fastRow(m, i, list.length)));
    updateFastRows();
    return;
  }
  updateFastRows();
}

/** Compact: `1  model  ×` plus Move up/Move down and drag reorder. No weight, no share %, no bar. */
function fastRow(m, i, n) {
  const provider = m.provider || "a";
  const model = baseModel(m.model, provider);
  const label = provider + "/" + model;
  const err = fastRowTierError(m) || rowErrs.get("fast:" + label);
  const go = (to, s) => { if (moveInPool("fast", i, to)) { pendingFocus = "fast:" + to + ":" + s; renderAll(); } };

  const up = el("button", {
    class: "btn ghost sm t-pin-move t-pin-fk", type: "button", "data-fk": "fast:" + i + ":up", text: "↑",
    "aria-label": "Move " + label + " up in fast", title: "Move up (tried earlier)",
    "aria-disabled": i === 0 ? "true" : null,
    onclick: () => { if (i > 0) go(i - 1, "up"); },
  });
  const down = el("button", {
    class: "btn ghost sm t-pin-move t-pin-fk", type: "button", "data-fk": "fast:" + i + ":down", text: "↓",
    "aria-label": "Move " + label + " down in fast", title: "Move down (tried later)",
    "aria-disabled": i === n - 1 ? "true" : null,
    onclick: () => { if (i < n - 1) go(i + 1, "down"); },
  });
  const rel = el("button", {
    class: "btn ghost sm t-pool-rel",
    "aria-label": "Release " + label + " from the usage-limit bench now",
    title: "release the bench now (the next usage-limit hit benches it again)",
    text: "Release",
    hidden: "hidden",
    onclick: () => releaseCooldown(label),
  });
  const x = el("button", {
    class: "btn ghost sm t-pool-x t-pin-fk", type: "button", "data-fk": "fast:" + i + ":x", text: "×",
    "aria-label": "Remove " + label + " from fast", title: "remove",
    onclick: () => {
      removeEntry("fast", i);
      const left = ((draft && draft.fast) || []).length;
      pendingFocus = left ? "fast:" + Math.min(i, left - 1) + ":x" : null;
      renderAll();
    },
  });
  const provKey = colorProvider(provider, model);
  const row = el("div", {
    class: "t-pool-row t-fast-row" + (err ? " has-err" : ""),
    "data-pool": "fast",
    "data-i": String(i),
    draggable: "true",
  },
    el("span", { class: "t-pin-ord num", "aria-hidden": "true", text: (i + 1) + "." }),
    el("span", { class: "t-pool-name mono", title: "drag to reorder · " + label, text: model }),
    provBadge(provKey),
    (provider === "muse" ? el("span", { class: "t-pool-tag muse", text: MUSE_BADGE }) : null),
    el("span", { class: "t-pool-benched", hidden: "hidden", title: "" }),
    rel,
    el("span", { class: "t-pin-ctl" }, up, down, x));
  tint(row, provKey);
  row.addEventListener("dragstart", (ev) => {
    ev.dataTransfer.setData("text/plain", JSON.stringify({ src: "fast", i, model, provider }));
    ev.dataTransfer.effectAllowed = "copyMove";
    row.classList.add("dragging");
  });
  row.addEventListener("dragend", () => row.classList.remove("dragging"));
  if (err) row.append(el("div", { class: "t-pool-row-err", role: "alert" }, V2.ui.status("error", err)));
  return row;
}

function updateFastRows() {
  const list = (draft && draft.fast) || [];
  if (!fastBox) return;
  for (const row of fastBox.querySelectorAll(".t-fast-row")) {
    const m = list[Number(row.dataset.i)];
    if (!m) continue;
    syncBenched(row, m);
    let errBox = row.querySelector(".t-pool-row-err");
    const err = fastRowTierError(m) || rowErrs.get("fast:" + entryKey(m));
    row.classList.toggle("has-err", Boolean(err));
    if (err) {
      if (!errBox) {
        errBox = el("div", { class: "t-pool-row-err", role: "alert" });
        row.append(errBox);
      }
      errBox.textContent = "";
      errBox.append(V2.ui.status("error", err));
    } else if (errBox) {
      errBox.remove();
    }
  }
}

/** Bench tag + Release button of one row (fast and pinned rows share the markup). */
function syncBenched(row, m) {
  const cd = cooldownFor(m);
  const benchedTag = row.querySelector(".t-pool-benched");
  if (benchedTag) {
    if (cd) {
      const clock = new Date(cd.until * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      benchedTag.hidden = false;
      benchedTag.textContent = "⏸ benched until " + clock;
      benchedTag.title = benchedTitle(cd);
    } else {
      benchedTag.hidden = true;
      benchedTag.textContent = "";
      benchedTag.title = "";
    }
  }
  const relBtn = row.querySelector(".t-pool-rel");
  if (relBtn) relBtn.hidden = !cd;
}

function renderBenchedNote() {
  if (!benchedNote) return;
  const keys = Object.keys(cooldowns);
  benchedNote.hidden = keys.length < 1;
  benchedNote.textContent = keys.length
    ? keys.length + " model(s) benched by provider usage limit — released automatically at reset time"
    : "";
  benchedNote.title = keys.join(", ");
}

function renderPoolNotices() {
  if (!rootEl) return;
  for (const p of POOLS.concat(["pinned"])) {
    const head = rootEl.querySelector(".t-pool-head[data-pool-err='" + p + "']");
    if (!head) continue;
    const err = rowErrs.get(p + ":");
    let note = head.querySelector(".t-pool-head-err");
    if (err) {
      if (!note) { note = el("span", { class: "t-pool-head-err", role: "alert" }); head.append(note); }
      note.textContent = err;
    } else if (note) note.remove();
  }
}

/* ── render: pinned job cards ── */

const NAME_HINT = "Lowercase letters, digits, - and _ · up to " + JOB_MAX + " characters · unique across every card";

function focusKeyOf(node) {
  if (!node || !node.dataset || !node.dataset.fk || !pinnedBox) return null;
  return typeof pinnedBox.contains === "function" && pinnedBox.contains(node) ? node.dataset.fk : null;
}

function focusKey(key) {
  if (!pinnedBox || !key) return;
  const n = Array.from(pinnedBox.querySelectorAll(".t-pin-fk")).find((x) => x.dataset && x.dataset.fk === key);
  if (!n || typeof n.focus !== "function") return;
  n.focus();
  if (n.tagName === "INPUT" && typeof n.setSelectionRange === "function") n.setSelectionRange(n.value.length, n.value.length);
}

function findName(cardIndex, name) {
  const c = findCard(cardIndex);
  return (c && (c.names || []).find((n) => n.name === name)) || null;
}

function renderPinnedControls() {
  const jevOn = Boolean(draft && draft.pinned.jev);
  if (jevBox) jevBox.checked = jevOn;
  if (privacyBox) privacyBox.hidden = !jevOn;
  if (fallbackBox) fallbackBox.hidden = !jevOn;
  if (defaultSel && draft) {
    defaultSel.textContent = "";
    defaultSel.append(el("option", { value: "", text: "None — tasks without a job fail" }));
    (draft.pinned.cards || []).forEach((c, i) => {
      const group = el("optgroup", { label: cardLabel(c, i) });
      for (const n of c.names || []) group.append(el("option", { value: n.name, text: n.name }));
      if ((c.names || []).length) defaultSel.append(group);
    });
    const want = draft.pinned.default_job || "";
    defaultSel.value = want;
    if (defaultSel.value !== want) defaultSel.value = ""; // a name that vanished
  }
  if (!pinnedBox) return;
  // When Jev is on, a name whose own text AND card description are both empty is a bare option
  for (const chip of pinnedBox.querySelectorAll(".t-pin-chip")) {
    const ci = Number(chip.dataset.card);
    const n = findName(ci, chip.dataset.name);
    const card = findCard(ci) || {};
    const bare = jevOn && n && !String(n.description || "").trim() && !String(card.description || "").trim();
    let warn = chip.querySelector(".t-pin-chip-warn");
    if (bare) {
      if (!warn) {
        warn = el("span", { class: "t-pin-chip-warn caption", text: "Decision model sees only the name — add a description" });
        chip.append(warn);
      }
    } else if (warn) warn.remove();
  }
}

/** Rebuild only when the structure changes, so the 4 s refresh never steals focus or typed text. */
function renderPinned() {
  if (!pinnedBox) return;
  const list = (draft && draft.pinned.cards) || [];
  const errs = [...rowErrs].filter(([k]) => k.indexOf("card:") === 0 || k.indexOf("pinned") === 0).map(([k, v]) => k + "=" + v);
  const notices = [...inlineNotices].filter(([k]) => k.indexOf("card:") === 0).map(([k, v]) => k + "=" + v.text);
  const tierSig = list.map((c) => (c.models || []).map((m) => (m.provider === "agy" ? agyTiersFor(m.model).join(",") : "")).join("|")).join(";");
  const shape = JSON.stringify([
    list.map((c, i) => [cardLabel(c, i), c.title || "", c.description || "",
      (c.names || []).map((n) => n.name + " " + (n.description || "")), (c.models || []).map(entryKey)]),
    defaultCliOf(draft), Boolean(pinAdd), expandedName,
    draft && draft.pinned.jev, draft && draft.pinned.default_job, draft && draft.pinned.default_boss, errs, notices, tierSig,
  ]);
  if (pinnedBox.dataset.shape !== shape) {
    const keep = pendingFocus || focusKeyOf(document.activeElement);
    pinnedBox.dataset.shape = shape;
    pinnedBox.textContent = "";
    buildPinned(list);
    pendingFocus = null;
    if (keep) focusKey(keep);
  } else if (pendingFocus) {
    focusKey(pendingFocus);
    pendingFocus = null;
  }
  renderPinnedControls();
  updatePinnedRows();
}

function buildPinned(list) {
  const grid = el("div", { class: "t-pin-grid" });
  list.forEach((card, i) => grid.append(jobCard(card, i)));
  grid.append(pinAdd ? addCardForm() : el("button", {
    class: "btn t-pin-add t-pin-fk",
    "data-fk": "pin-add",
    text: "+ Add card",
    onclick: () => { pinAdd = { value: "" }; pendingFocus = "pin-add-input"; renderPinned(); },
  }));
  pinnedBox.append(grid);
}

function addCardForm() {
  const msgId = "t-pin-new-msg";
  const input = el("input", {
    type: "text",
    id: "t-pin-new",
    class: "t-pin-input t-pin-title-input mono t-pin-fk",
    "data-fk": "pin-add-input",
    autocomplete: "off",
    autocapitalize: "none",
    spellcheck: "false",
    placeholder: "Card title, e.g. snippet",
    "aria-label": "New card title",
    "aria-describedby": msgId,
  });
  input.value = pinAdd.value || "";
  const msg = el("p", { class: "t-pin-msg caption", id: msgId, "aria-live": "polite" });
  const check = () => {
    const v = input.value.trim();
    const err = v.length > TITLE_MAX ? "Use at most " + TITLE_MAX + " characters (now " + v.length + ")." : null;
    msg.textContent = err || "Optional — a card can be left untitled and is then named by its first job name.";
    msg.classList.toggle("err", Boolean(err));
    if (err) input.setAttribute("aria-invalid", "true");
    else input.removeAttribute("aria-invalid");
    return err;
  };
  const submit = () => {
    if (check()) { input.focus(); return; }
    const at = addCard(input.value.trim());
    pinAdd = null;
    pendingFocus = "card:" + at + ":add-name";
    renderAll();
  };
  input.addEventListener("input", () => { pinAdd.value = input.value; check(); });
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") { ev.preventDefault(); submit(); }
    else if (ev.key === "Escape") {
      ev.preventDefault(); ev.stopPropagation();
      pinAdd = null; pendingFocus = "pin-add"; renderPinned();
    }
  });
  check();
  return el("div", { class: "t-pin-form" },
    el("label", { class: "t-pin-label", for: "t-pin-new", text: "New card" }),
    el("div", { class: "t-pin-form-row" },
      input,
      el("button", { class: "btn", type: "button", text: "Add card", onclick: submit }),
      el("button", { class: "btn ghost", type: "button", text: "Cancel", onclick: () => { pinAdd = null; pendingFocus = "pin-add"; renderPinned(); } })),
    msg);
}

function jobCard(card, i) {
  const label = cardLabel(card, i);
  const fk = (s) => "card:" + i + ":" + s;
  const models = card.models || [];
  const names = card.names || [];
  const notice = inlineNotices.get("card:" + i);
  const section = el("section", {
    class: "t-pin-card",
    "aria-label": "Pinned card " + label,
    "data-card": label,
    "data-i": String(i),
  });

  const titleInput = el("input", {
    type: "text",
    class: "t-pin-title t-pin-title-input t-pin-fk mono",
    "data-fk": fk("title"),
    value: card.title || "",
    maxlength: String(TITLE_MAX + 20),
    placeholder: names[0] ? names[0].name : "Card title",
    "aria-label": "Title of card " + label,
    oninput: (ev) => setCardTitle(i, ev.target.value),
  });
  titleInput.value = card.title || "";
  const del = el("button", {
    class: "btn ghost sm t-pin-del t-pin-fk", type: "button", "data-fk": fk("delete"),
    text: "×",
    "aria-label": "Delete card " + label + " — " + names.length + " name" + (names.length === 1 ? "" : "s")
      + ", " + models.length + " model" + (models.length === 1 ? "" : "s"),
    title: "Delete card " + label + " — Undo appears in the notification; nothing is written until Save",
    onclick: () => { deleteCard(i); renderAll(); },
  });
  section.append(el("div", { class: "t-pin-card-head" }, titleInput, del));

  const descCount = el("span", { class: "caption num t-pin-count" });
  const descInput = el("input", {
    type: "text",
    class: "t-pin-card-desc t-pin-fk",
    "data-fk": fk("desc"),
    value: card.description || "",
    maxlength: String(DESC_MAX + 40),
    placeholder: "What these jobs are for, used by the decision model",
    "aria-label": "Description of card " + label,
    oninput: (ev) => {
      setCardDescription(i, ev.target.value);
      descCount.textContent = ev.target.value.length + " / " + DESC_MAX;
    },
  });
  descInput.value = card.description || "";
  descCount.textContent = (card.description || "").length + " / " + DESC_MAX;
  section.append(el("div", { class: "t-pin-desc-row" }, descInput, descCount));

  const namesBox = el("div", { class: "t-pin-names", role: "group", "aria-label": "Job names of card " + label });
  for (const n of names) namesBox.append(nameChip(card, i, n, label));
  namesBox.append(nameInput(i, label));
  section.append(namesBox);

  if (notice) {
    section.append(el("div", { class: "t-pool-refusal t-pin-refusal", role: "alert" }, V2.ui.status(notice.kind, notice.text)));
  }

  if (!models.length) {
    section.append(el("p", { class: "t-pin-drop t-pin-drop-empty", text: "No models yet. Use + Add model to get started." }));
  } else {
    const ol = el("ol", { class: "t-pin-list", role: "list", "aria-label": "Models for " + label });
    models.forEach((m, j) => ol.append(pinRow(card, i, m, j, models.length, label)));
    section.append(ol, el("p", { class: "t-pin-drop caption", text: "Drop a model here to add it to this card" }));
  }
  if (!names.length) {
    section.append(el("p", {
      class: "caption t-pin-warn", role: "status",
      text: "No job names — the decision model and specs cannot reach this card",
    }));
  }
  section.append(el("div", { class: "t-pin-card-foot" }, addModelButton("pinned", i, label)));
  bindPinDrop(section, i);
  return section;
}

function nameChip(card, cardIndex, n, label) {
  const open = expandedName === cardIndex + ":" + n.name;
  const chip = el("div", {
    class: "t-pin-chip" + (open ? " is-open" : ""),
    "data-card": String(cardIndex),
    "data-name": n.name,
    draggable: "true",
  },
    el("button", {
      class: "t-pin-chip-btn t-pin-fk", type: "button",
      "data-fk": "card:" + cardIndex + ":chip:" + n.name,
      "aria-expanded": String(open),
      "aria-label": "Job name " + n.name + " in " + label + (n.description ? "" : " (no description)"),
      text: n.name,
      onclick: () => {
        expandedName = open ? null : cardIndex + ":" + n.name;
        pendingFocus = "card:" + cardIndex + ":chip:" + n.name;
        renderPinned();
      },
    }),
    el("button", {
      class: "t-pin-chip-x", type: "button", text: "×",
      "aria-label": "Remove job name " + n.name + " from " + label,
      title: "remove this job name",
      onclick: () => {
        removeName(cardIndex, n.name);
        pendingFocus = "card:" + cardIndex + ":add-name";
        renderAll();
      },
    }));
  chip.addEventListener("dragstart", (ev) => {
    ev.dataTransfer.setData("text/plain", JSON.stringify({ src: "chip", name: n.name, from: cardIndex }));
    ev.dataTransfer.effectAllowed = "move";
    chip.classList.add("dragging");
  });
  chip.addEventListener("dragend", () => chip.classList.remove("dragging"));
  if (open) {
    const desc = el("input", {
      type: "text",
      class: "t-pin-name-desc t-pin-fk",
      "data-fk": "card:" + cardIndex + ":desc:" + n.name,
      value: n.description || "",
      maxlength: String(DESC_MAX + 40),
      placeholder: "One line for the decision model — what this job name means",
      "aria-label": "Description of job name " + n.name,
      oninput: (ev) => setNameDescription(cardIndex, n.name, ev.target.value),
    });
    desc.value = n.description || "";
    // keyboard parity for dragging a chip to another card
    const moveSel = el("select", {
      class: "t-pin-move-to t-pin-fk",
      "data-fk": "card:" + cardIndex + ":move:" + n.name,
      "aria-label": "Move job name " + n.name + " to another card",
      onchange: (ev) => {
        const to = parseInt(ev.target.value, 10);
        if (Number.isFinite(to) && moveName(cardIndex, n.name, to)) {
          pendingFocus = "card:" + to + ":chip:" + n.name;
          renderAll();
        }
      },
    });
    moveSel.append(el("option", { value: "", text: "Move to card…" }));
    (draft.pinned.cards || []).forEach((c, k) => {
      if (k !== cardIndex) moveSel.append(el("option", { value: String(k), text: cardLabel(c, k) }));
    });
    chip.append(el("div", { class: "t-pin-name-open" }, desc, moveSel));
  }
  return chip;
}

function nameInput(cardIndex, label) {
  const msgId = "card:" + cardIndex + ":name-msg";
  const input = el("input", {
    type: "text",
    class: "t-pin-name-input mono t-pin-fk",
    "data-fk": "card:" + cardIndex + ":add-name",
    value: "",
    autocomplete: "off",
    autocapitalize: "none",
    spellcheck: "false",
    placeholder: "+ name",
    "aria-label": "Add a job name to " + label,
    "aria-describedby": msgId,
  });
  const msg = el("p", { class: "t-pin-msg caption", id: msgId, "aria-live": "polite" });
  const taken = nameOwners(draft.pinned);
  const check = () => {
    const v = input.value.trim();
    if (!v && !input.dataset.touched) {
      msg.textContent = NAME_HINT;
      msg.classList.remove("err");
      input.removeAttribute("aria-invalid");
      return null;
    }
    let err = jobNameError(v);
    if (!err && taken.has(v)) err = v + " is already in card " + taken.get(v).label;
    if (!err && allNames(draft.pinned).length >= NAMES_CAP) err = "At most " + NAMES_CAP + " job names in total.";
    msg.textContent = err || NAME_HINT;
    msg.classList.toggle("err", Boolean(err));
    if (err) input.setAttribute("aria-invalid", "true");
    else input.removeAttribute("aria-invalid");
    return err;
  };
  input.addEventListener("input", () => { input.dataset.touched = "1"; check(); });
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      input.dataset.touched = "1";
      if (check()) { input.focus(); return; }
      const v = input.value.trim();
      if (addName(cardIndex, v)) {
        input.value = "";
        delete input.dataset.touched;
        pendingFocus = "card:" + cardIndex + ":add-name";
        renderAll();
      } else {
        check();
        input.focus();
      }
    } else if (ev.key === "Escape") {
      ev.preventDefault(); ev.stopPropagation();
      input.value = "";
      delete input.dataset.touched;
      check();
    }
  });
  check();
  return el("div", { class: "t-pin-name-form" }, input, msg);
}

/** "Add model": the keyboard route into the catalog; its Add menus then list this card first. */
function addModelButton(pool, index, label = POOL_VIEWS[pool], onAdd = () => openModelDrawer(pool, index)) {
  return el("button", {
    class: "btn sm t-pool-add-model" + (index == null ? "" : " t-pin-add-model t-pin-fk"), type: "button",
    "data-fk": index == null ? null : "card:" + index + ":add",
    text: "+ Add model", "aria-label": "Add model to " + label, "aria-haspopup": "dialog",
    onclick: onAdd,
  });
}

function openModelDrawer(pool, index) {
  if (!draft || saving || pool === "usage") return;
  const pinned = pool === "pinned";
  const cards = draft.pinned.cards;
  if (index != null && !cards[index]) return;
  const label = (i) => cardLabel(cards[i], i);
  const targetName = index != null ? label(index) : pinned ? "Pinned" : POOL_VIEWS[pool];
  const configHash = saved.hash;
  const models = [...catalogRows().values()];
  const providers = [...new Set(models.map(defaultProvider))].sort();
  let providerFilter = "", target = index ?? 0;
  const search = el("input", {
    type: "search", placeholder: "Search models", "aria-label": "Search models", autocomplete: "off",
  });
  const filters = el("div", { class: "t-pool-picker-chips", role: "group", "aria-label": "Filter by provider" });
  const count = el("p", { class: "caption", role: "status" });
  const list = el("div", { class: "t-pool-picker-list" });
  const dest = pinned && index == null && cards.length ? el("select", { "aria-label": "Pinned card" }) : null;
  if (dest) {
    cards.forEach((_, i) => dest.append(el("option", { value: String(i), text: label(i) })));
    dest.addEventListener("change", () => { target = Number(dest.value); render(); });
  }
  const content = el("div", { class: "t-pool-picker" },
    el("div", { class: "t-pool-picker-filters" }, dest, search, filters, count), list);
  for (const message of [catalog?.error, ...(catalog?.cli_errors || [])].filter(Boolean)) {
    content.append(el("p", { class: "caption", text: message }));
  }
  const options = ["", ...providers];
  const chips = options.map((provider) => el("button", {
    class: "btn sm", type: "button", text: provider || "All", "aria-pressed": String(!provider),
    onclick: () => {
      providerFilter = provider;
      chips.forEach((chip, i) => chip.setAttribute("aria-pressed", String(options[i] === provider)));
      render();
    },
  }));
  filters.append(...chips);
  function render() {
    list.textContent = "";
    if (pinned && !cards.length) {
      count.textContent = "Create a pinned card before adding models.";
      list.append(el("button", { class: "btn sm", type: "button", text: "+ Add card", onclick: () => {
        modelDrawer.close();
        pinAdd = { value: "" };
        pendingFocus = "pin-add-input";
        renderPinned();
      } }));
      return;
    }
    const q = search.value.trim().toLowerCase();
    const visible = models.filter((m) => (!providerFilter || defaultProvider(m) === providerFilter) && catalogMatches(m, q));
    count.textContent = visible.length ? visible.length + (visible.length === 1 ? " model" : " models")
      : q || providerFilter ? "No matching models. Try another search or provider." : "No models in the catalog.";
    const entries = pinned ? findCard(target)?.models || [] : draft[pool];
    for (const m of visible) {
      const provider = defaultProvider(m), model = baseModel(m.model, provider);
      const provKey = colorProvider(provider, model, m.subgroup);
      const entry = { provider, model };
      const added = entries.some((e) => sameEntry(e, entry));
      const restriction = !catalogUsable(m) ? "Boss only" : pool === "fast" ? fastRowTierError(entry) : null;
      const disabled = added || Boolean(restriction);
      const status = added ? "Already added" : restriction || "Available";
      list.append(tint(el("div", { class: "t-pool-picker-row" },
        el("div", {}, el("div", { class: "mono", text: model }),
          el("p", { class: "caption" }, provBadge(provKey), " " + status)),
        el("button", {
          class: "btn sm", type: "button", text: added ? "Added" : "+ Add",
          "aria-label": "Add " + provider + " model " + model, disabled: disabled ? "disabled" : null,
          onclick: () => {
            if (disabled || saving) return;
            if (saved.hash !== configHash) {
              modelDrawer.close();
              rootCtx.toast("Pool config changed. Open the model picker again.", { kind: "warn" });
              return;
            }
            if (!(pinned ? addPinnedModel(entry, target) : addEntry(entry, pool))) return;
            modelDrawer.close();
            renderAll();
            rootCtx.toast("Added " + model + " to " + (pinned ? label(target) : targetName), { kind: "ok" });
          },
        })), provKey));
    }
  }
  search.addEventListener("input", render);
  render();
  modelDrawer?.close();
  modelDrawer = V2.ui.drawer({ title: "Add model to " + targetName, content, onClose: () => { modelDrawer = null; } });
}

function pinRow(card, cardIndex, m, i, n, label) {
  const provider = m.provider || "a";
  const model = baseModel(m.model, provider);
  const key = provider + "/" + model;
  const err = rowErrs.get("card:" + cardIndex + ":" + key);
  const fk = (s) => "card:" + cardIndex + ":" + i + ":" + s;
  const go = (to, s) => { if (movePinnedModel(cardIndex, i, to)) { pendingFocus = "card:" + cardIndex + ":" + to + ":" + s; renderAll(); } };
  const agyTiers = provider === "agy" ? agyTiersFor(model) : [];

  // aria-disabled (not disabled) at the ends, so a moved button keeps keyboard focus
  const up = el("button", {
    class: "btn ghost sm t-pin-move t-pin-fk", type: "button", "data-fk": fk("up"), text: "↑",
    "aria-label": "Move " + key + " up in " + label, title: "Move up",
    "aria-disabled": i === 0 ? "true" : null,
    onclick: () => { if (i > 0) go(i - 1, "up"); },
  });
  const down = el("button", {
    class: "btn ghost sm t-pin-move t-pin-fk", type: "button", "data-fk": fk("down"), text: "↓",
    "aria-label": "Move " + key + " down in " + label, title: "Move down",
    "aria-disabled": i === n - 1 ? "true" : null,
    onclick: () => { if (i < n - 1) go(i + 1, "down"); },
  });
  const rel = el("button", {
    class: "btn ghost sm t-pool-rel",
    "aria-label": "Release " + key + " from the usage-limit bench now",
    title: "release the bench now (the next usage-limit hit benches it again)",
    text: "Release",
    hidden: "hidden",
    onclick: () => releaseCooldown(key),
  });
  const x = el("button", {
    class: "btn ghost sm t-pool-x t-pin-fk", type: "button", "data-fk": fk("x"), text: "×",
    "aria-label": "Remove " + key + " from " + label, title: "remove",
    onclick: () => {
      removePinnedModel(cardIndex, i);
      const left = ((findCard(cardIndex) || {}).models || []).length;
      pendingFocus = left ? "card:" + cardIndex + ":" + Math.min(i, left - 1) + ":x" : "card:" + cardIndex + ":add";
      renderAll();
    },
  });

  const provKey = colorProvider(provider, model);
  const row = el("li", {
    class: "t-pin-row" + (err ? " has-err" : ""),
    draggable: "true",
    "data-card": String(cardIndex),
    "data-i": String(i),
  },
    el("span", { class: "t-pin-ord num", "aria-hidden": "true", text: (i + 1) + "." }),
    el("span", { class: "t-pin-main" },
      el("span", { class: "t-pool-name mono", title: "drag to reorder · drop on another card to copy", text: key }),
      agyTiers.length ? el("span", { class: "caption mono t-pin-agy-tiers", text: "agy tiers: " + agyTiers.join(" · ") }) : null,
      el("span", { class: "t-pool-benched", hidden: "hidden", title: "" }),
      provBadge(provKey),
      (provider === "muse" ? el("span", { class: "t-pool-tag muse", text: MUSE_BADGE }) : null),
      rel),
    el("span", { class: "t-pin-ctl" }, up, down, x));
  tint(row, provKey);
  row.addEventListener("dragstart", (ev) => {
    ev.dataTransfer.setData("text/plain", JSON.stringify({
      src: "pinned", card: cardIndex, i, model, provider,
    }));
    ev.dataTransfer.effectAllowed = "copyMove";
    row.classList.add("dragging");
  });
  row.addEventListener("dragend", () => row.classList.remove("dragging"));
  if (err) row.append(el("div", { class: "t-pool-row-err t-pin-row-err", role: "alert" }, V2.ui.status("error", err)));
  return row;
}

/** In place: bench tags on pinned rows. */
function updatePinnedRows() {
  if (!pinnedBox) return;
  for (const row of pinnedBox.querySelectorAll(".t-pin-row")) {
    const card = findCard(Number(row.dataset.card));
    const m = card && (card.models || [])[Number(row.dataset.i)];
    if (!m) continue;
    syncBenched(row, m);
  }
}

function insertIndex(zone, y) {
  const rows = Array.from(zone.querySelectorAll(".t-pin-row, .t-fast-row"));
  for (let i = 0; i < rows.length; i++) {
    const r = rows[i].getBoundingClientRect();
    if (y < r.top + r.height / 2) return i;
  }
  return rows.length;
}

function markInsert(zone, idx) {
  const rows = Array.from(zone.querySelectorAll(".t-pin-row, .t-fast-row"));
  rows.forEach((r, i) => {
    r.classList.toggle("drop-before", i === idx);
    r.classList.toggle("drop-after", idx === rows.length && i === rows.length - 1);
  });
}

/** Catalog / another card's model -> insert at the pointer; same card -> reorder; a chip -> move the name. */
function bindPinDrop(section, cardIndex) {
  section.addEventListener("dragover", (ev) => {
    ev.preventDefault();
    section.classList.add("over");
    markInsert(section, insertIndex(section, ev.clientY));
  });
  section.addEventListener("dragleave", (ev) => {
    if (ev.relatedTarget && section.contains(ev.relatedTarget)) return;
    section.classList.remove("over");
    markInsert(section, -1);
  });
  section.addEventListener("drop", (ev) => {
    ev.preventDefault();
    ev.stopPropagation();
    const at = insertIndex(section, ev.clientY);
    section.classList.remove("over");
    markInsert(section, -1);
    let d;
    try { d = JSON.parse(ev.dataTransfer.getData("text/plain")); } catch { return; }
    if (!draft || !d) return;
    if (d.src === "chip") {
      moveName(Number(d.from), String(d.name), cardIndex);
    } else if (d.model) {
      const entry = { model: d.model, provider: d.provider || "a" };
      if (d.src === "pinned" && Number(d.card) === cardIndex) {
        movePinnedModel(cardIndex, Number(d.i), at > Number(d.i) ? at - 1 : at);
      } else {
        addPinnedModel(entry, cardIndex, at);
      }
    }
    renderAll();
  });
}

/* ── render: chrome (status, buttons, logs, nav) ── */

function renderChanges() {
  if (!changesBox) return;
  changesBox.textContent = "";
  const changes = poolDiff(saved, draft);
  if (!changes.length) {
    changesBox.append(el("p", { class: "caption", text: "no unsaved changes" }));
    return;
  }
  for (const c of changes) changesBox.append(el("div", { class: "t-pool-chg " + c.cls, text: c.text }));
}

function renderHistory() {
  if (!histBox) return;
  histBox.textContent = "";
  if (!history.length) {
    histBox.append(el("p", { class: "caption", text: "no saves yet" }));
    return;
  }
  for (const e of history) {
    const box = el("div", { class: "t-pool-hist" },
      el("span", { class: "caption", text: e.ts ? new Date(e.ts * 1000).toLocaleString() : "—" }),
      " ",
      el("strong", { text: e.action || "save" }));
    const chgs = e.changes || [];
    if (!chgs.length) box.append(el("div", { class: "caption", text: "no change" }));
    else for (const c of chgs) box.append(el("div", { class: "t-pool-chg", text: c }));
    histBox.append(box);
  }
}

function renderStatus() {
  const warn = rootEl?.querySelector(".t-harness-warn");
  if (warn) {
    const cli = defaultCliOf(draft);
    const missingPi = cli === "pi" && saved?.pi_found === false;
    const missingMaki = cli === "maki" && saved?.maki_found === false;
    warn.hidden = !(missingPi || missingMaki);
    if (missingPi || missingMaki) {
      warn.textContent = "";
      warn.append(V2.ui.status("warn", missingMaki
        ? (saved?.pi_found ? "Maki is not installed — new chats and workers fall back to Pi" : "Neither Maki nor Pi is installed")
        : (saved?.maki_found ? "Pi is not installed — new chats and workers fall back to Maki" : "Pi is not installed on this host")));
    }
  }
  for (const input of rootEl?.querySelectorAll("[data-cli-path]") || []) {
    const cli = input.dataset.cliPath;
    const resolved = saved?.resolved_cli_paths?.[cli] || "";
    input.placeholder = resolved || (cli === "pi" ? "/opt/homebrew/bin/pi" : "~/.local/bin/maki");
    input.disabled = !draft || saving;
    if (document.activeElement !== input) input.value = cliPathsOf(draft)[cli];
    const badge = rootEl.querySelector('[data-cli-status="' + cli + '"]');
    const found = Boolean(saved?.[cli + "_found"]);
    if (badge) { badge.textContent = ""; badge.append(V2.ui.status(found ? "ok" : "warn", found ? (resolved || "found") : "not found")); }
  }
  for (const btn of rootEl?.querySelectorAll("[data-default-cli]") || []) {
    btn.disabled = !draft || saving;
    btn.setAttribute("aria-pressed", String(btn.dataset.defaultCli === defaultCliOf(draft)));
  }
  const n = poolDiff(saved, draft).length;
  const dirty = isDirty(n);
  const unsaved = n + " unsaved change" + (n === 1 ? "" : "s");
  if (stickyBar) {
    stickyBar.hidden = !dirty;
    const summary = conflict ? unsaved + " · Config changed" : unsaved;
    if (stickyCount.textContent !== summary) stickyCount.textContent = summary;
  }
  const missingTiers = missingFastTierModels();
  const tierBlockSummary = fastTierSummaryText();
  const tierBlockReason = tierBlockSummary
    ? tierBlockSummary + " (" + missingTiers.map((x) => x.err).join("; ") + ")"
    : "";
  if (statusSlot) {
    statusSlot.textContent = "";
    if (conflict) statusSlot.append(V2.ui.status("error", "config changed elsewhere — Discard to reload"));
    else if (saving) statusSlot.append(V2.ui.status("running", "saving…"));
    else if (tierBlockSummary) statusSlot.append(V2.ui.status("error", tierBlockSummary));
    else if (dirty) statusSlot.append(V2.ui.status("warn", unsaved));
    else statusSlot.append(V2.ui.status("ok", "saved"));
  }
  for (const button of [saveBtn, stickySave]) {
    if (!button) continue;
    button.disabled = saving || !dirty || conflict || Boolean(tierBlockSummary);
    button.textContent = saving ? "Saving…" : "Save";
    if (tierBlockReason) {
      button.title = "Save disabled: " + tierBlockReason;
      button.setAttribute("aria-description", tierBlockReason);
    } else {
      button.removeAttribute("title");
      button.removeAttribute("aria-description");
    }
  }
  for (const button of [discardBtn, stickyDiscard]) if (button) button.disabled = saving || !dirty;
  for (const button of rootEl?.querySelectorAll(".t-pool-add-model") || []) button.disabled = !draft || saving;
  if (resetBtn) resetBtn.disabled = saving || !(saved && saved.defaults_available !== false);
  pushNavMeta();
}

function pushNavMeta() {
  const slot = document.querySelector('[data-nav-meta="pool"]');
  if (!slot) return;
  slot.textContent = "";
  if (isDirty()) slot.append(V2.ui.status("warn", "unsaved"));
}

function renderAll() {
  renderCatalog();
  renderModes();
  renderPools();
  renderPinnedControls();
  renderChanges();
  renderHistory();
  renderStatus();
  if (rootCtx) rootCtx.setFreshness(Date.now() / 1000);
}

/* ── usage stats (/api/pools/stats) ── */

function resolveUsageWindow(ctx) {
  const fromParam = ctx && ctx.params && (ctx.params.window || ctx.params.usage);
  if (fromParam === "24h" || fromParam === "7d") return fromParam;
  const fromStore = localStore.get(USAGE_WIN_KEY);
  return (fromStore === "24h" || fromStore === "7d") ? fromStore : "24h";
}

function setUsageWindow(win) {
  if (win !== "24h" && win !== "7d") return;
  usageWindow = win;
  localStore.set(USAGE_WIN_KEY, win);
  if (rootCtx && typeof rootCtx.setParams === "function") rootCtx.setParams({ window: win }, { replace: true });
  syncUsageToggle();
  renderUsage();
}

function syncUsageToggle() {
  for (const w of USAGE_WINDOWS) {
    const b = usageSegBtns[w.id];
    if (b) b.setAttribute("aria-pressed", String(usageWindow === w.id));
  }
}

async function loadUsage(seq = mountSeq) {
  if (!usageData) usageLoading = true;
  try {
    const data = await V2.api.get("/api/pools/stats");
    if (seq !== mountSeq) return;
    usageData = data;
    usageErr = null;
  } catch (e) {
    if (seq === mountSeq) usageErr = (e && e.message) || "Failed to load usage stats";
  } finally {
    if (seq === mountSeq) usageLoading = false;
  }
}

function formatErrorRateCell(row) {
  const errs = Number(row.errors) || 0;
  const att = Number(row.attempts) || 0;
  const rate = att > 0 ? errs / att : (Number(row.error_rate) || 0);
  const pctText = Math.round(rate * 100) + "%";
  if (errs === 0) return el("span", { class: "num", text: "0%" });
  const node = V2.ui.status(rate >= 0.25 ? "error" : "warn", pctText + " (" + (rate >= 0.25 ? "high" : "elevated") + ")");
  node.classList.add("num", "t-pool-err-rate");
  node.title = errs + " error" + (errs === 1 ? "" : "s") + " / " + att + " attempt" + (att === 1 ? "" : "s");
  return node;
}

function formatLastErrorCell(row) {
  const le = row.last_error;
  if (!le) return el("span", { class: "caption", text: "—" });
  const outcome = String(le.outcome || "error");
  const fullReason = le.reason ? String(le.reason) : "";
  const shortReason = fullReason.length > 44 ? fullReason.slice(0, 44) + "…" : fullReason;
  const tooltip = [outcome, fullReason, le.ts ? V2.fmt.abs(le.ts) : ""].filter(Boolean).join(" — ");
  return el("span", { class: "t-pool-last-err", title: tooltip },
    el("span", { class: "t-pool-err-outcome mono", text: outcome }),
    shortReason ? el("span", { class: "t-pool-err-reason secondary", text: " · " + shortReason }) : null);
}

function renderUsage() {
  if (!usageBox) return;
  syncUsageToggle();
  const ledger = (usageData && usageData.ledger) || null;
  if (usageCaptionEl) {
    if (ledger && ledger.first_ts) {
      usageCaptionEl.textContent = "Recorded since " + new Date(ledger.first_ts * 1000).toLocaleString();
      usageCaptionEl.title = V2.fmt.abs(ledger.first_ts) + " (" + (ledger.lines || 0) + " attempts logged)";
    } else {
      usageCaptionEl.textContent = "Recorded since — (no ledger yet)";
      usageCaptionEl.title = "";
    }
  }
  const winObj = (usageData && usageData.windows && usageData.windows[usageWindow]) || null;
  if (usageSummaryEl) {
    usageSummaryEl.textContent = (ledger && ledger.exists && winObj)
      ? V2.fmt.num(winObj.attempts || 0) + " attempt" + (winObj.attempts === 1 ? "" : "s")
        + " · " + V2.fmt.num(winObj.errors || 0) + " error" + (winObj.errors === 1 ? "" : "s")
      : "";
  }

  usageBox.textContent = "";
  if (usageLoading && !usageData) { usageBox._sk = V2.ui.skeleton(usageBox, 3, "table"); return; }
  if (usageErr && !usageData) {
    V2.ui.error(usageBox, {
      what: "Couldn't load model usage statistics",
      why: usageErr,
      onRetry: () => { loadUsage().then(renderUsage); },
    });
    return;
  }
  if (!usageData || !ledger || !ledger.exists) {
    V2.ui.empty(usageBox, {
      title: "No attempts recorded yet",
      body: "No attempts recorded yet. The runner starts writing ~/.santawork/model-attempts.jsonl from the next swarm run.",
    });
    return;
  }
  const rows = (winObj && winObj.models) || [];
  if (!rows.length) {
    V2.ui.empty(usageBox, {
      title: "No attempts in this window",
      body: "Nothing was recorded in the last " + (usageWindow === "7d" ? "7 days" : "24 hours") + ".",
    });
    return;
  }
  V2.ui.table(usageBox, {
    columns: [
      { key: "model", label: "Model", render: (r) => {
        const provider = r.provider || "a";
        const provKey = colorProvider(provider, r.model);
        const id = provider + "/" + r.model;
        return tint(el("span", { class: "t-pool-usage-model" },
          el("span", { class: "mono", text: id }),
          provBadge(provKey),
          el("span", { class: "t-pool-tag", text: r.pool || "pinned" })), provKey);
      } },
      { key: "pool", label: "Pool" },
      { key: "attempts", label: "Attempts", align: "right", mono: true },
      { key: "errors", label: "Errors", align: "right", mono: true },
      { key: "error_rate", label: "Error rate", align: "right", render: formatErrorRateCell },
      { key: "last_error", label: "Last error", render: formatLastErrorCell },
    ],
    rows,
    rowKey: (r) => (r.pool || "") + ":" + (r.provider || "a") + "/" + (r.model || ""),
  });
}

/* ── drag & drop onto a pool zone ── */

function parseDrop(ev) {
  try { return JSON.parse(ev.dataTransfer.getData("text/plain")); } catch { return null; }
}

function bindDropZone(zone, target) {
  zone.addEventListener("dragover", (ev) => {
    ev.preventDefault();
    zone.classList.add("over");
    markInsert(zone, insertIndex(zone, ev.clientY));
  });
  zone.addEventListener("dragleave", (ev) => {
    if (ev.relatedTarget && zone.contains(ev.relatedTarget)) return;
    zone.classList.remove("over");
    markInsert(zone, -1);
  });
  zone.addEventListener("drop", (ev) => {
    ev.preventDefault();
    zone.classList.remove("over");
    const at = insertIndex(zone, ev.clientY);
    markInsert(zone, -1);
    const d = parseDrop(ev);
    if (!draft || !d || !d.model) return;
    const entry = { model: d.model, provider: d.provider || "a" };
    if (d.src === target) {
      if (target === "fast") moveInPool("fast", Number(d.i), at > Number(d.i) ? at - 1 : at);
    } else if (d.src === "catalog" || d.src === "pinned") {
      const added = addEntry(entry, target);
      if (added && target === "fast" && at < (draft.fast || []).length) moveInPool("fast", draft.fast.length - 1, at);
    }
    renderAll();
  });
}

/* ── leave guard (hash nav + unload) ── */

function bindLeaveGuard() {
  const onBeforeUnload = (ev) => {
    if (!isDirty()) return;
    ev.preventDefault();
    ev.returnValue = "";
  };
  window.addEventListener("beforeunload", onBeforeUnload);

  const onClick = (ev) => {
    if (ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
    const a = ev.target.closest && ev.target.closest('a[href^="#/"]');
    if (!a) return;
    const href = a.getAttribute("href") || "";
    if (!isDirty() || href === "#/pool" || href.indexOf("#/pool?") === 0) return;
    ev.preventDefault();
    (rootCtx ? rootCtx.confirm({
      title: "Leave with unsaved pool changes?",
      body: "Your pool and pinned job card edits are not saved to config/santawork.json.",
      confirmLabel: "Leave without saving",
      cancelLabel: "Stay on Models",
      danger: true,
    }) : Promise.resolve(false)).then((ok) => { if (ok) location.hash = href; });
  };
  document.addEventListener("click", onClick, true);
  navClickOff = () => {
    document.removeEventListener("click", onClick, true);
    window.removeEventListener("beforeunload", onBeforeUnload);
  };
}

/* ── mount / unmount ── */

function modeTick(mode, labelText) {
  const box = el("input", {
    type: "checkbox",
    class: "t-mode-tick",
    "data-mode": mode,
    "aria-label": labelText + " pool on",
    onchange: (ev) => setMode(mode, Boolean(ev.target.checked)),
  });
  modeTicks[mode] = box;
  return el("label", { class: "t-mode-label" }, box, el("span", { text: labelText }));
}

function mount(elRoot, ctx) {
  const mySeq = ++mountSeq;
  const stale = () => mySeq !== mountSeq || rootCtx !== ctx;
  rootEl = elRoot;
  rootCtx = ctx;
  modeTicks = {};
  usageWindow = resolveUsageWindow(ctx);

  const actions = ctx.actions;
  actions.textContent = "";
  statusSlot = el("span", { class: "t-pool-status" });
  discardBtn = el("button", { class: "btn", text: "Discard", onclick: discard, title: "Revert to the last saved pools" });
  resetBtn = el("button", {
    class: "btn danger", text: "Reset default",
    title: "write config/santawork-default.json back into config/santawork.json",
    onclick: resetDefault,
  });
  saveBtn = el("button", { class: "btn primary", text: "Save", onclick: save });
  actions.append(statusSlot, discardBtn, resetBtn, saveBtn);

  const wrap = el("div", { class: "t-pool" });
  benchedNote = el("p", { class: "caption t-pool-benched-note", role: "status", hidden: "hidden" });
  modeReason = el("p", { class: "caption t-mode-reason", role: "status", hidden: "hidden" });
  const editor = el("div", { class: "t-pool-editor" });
  const poolsSection = el("section", { class: "t-pools-section", "aria-label": "Model pools", "data-mob-tab": "pinned" });
  const mobTabs = el("div", { class: "t-pool-mob-tabs", role: "group", "aria-label": "Pool view" });
  const toolbar = el("div", { class: "t-pool-mob-toolbar" });
  const catalogToggle = el("button", {
    class: "btn ghost sm t-pool-catalog-toggle", type: "button", text: "Browse full catalog ▸",
    "aria-expanded": "false", "aria-controls": "pool-catalog-panel",
    onclick: () => {
      const open = catalogToggle.getAttribute("aria-expanded") !== "true";
      catalogToggle.setAttribute("aria-expanded", String(open));
      catalogToggle.textContent = "Browse full catalog " + (open ? "▾" : "▸");
      editor.setAttribute("data-catalog-open", String(open));
    },
  });
  const mobileAdd = addModelButton("pinned", null, "Pinned", () => openModelDrawer(poolsSection.dataset.mobTab));
  toolbar.append(mobileAdd, catalogToggle);
  for (const [view, label] of Object.entries(POOL_VIEWS)) {
    mobTabs.append(el("button", {
      class: "btn sm", type: "button", text: label, "data-view": view,
      "aria-controls": "pool-view-" + view, "aria-pressed": String(view === "pinned"),
      onclick: () => {
        poolsSection.setAttribute("data-mob-tab", view);
        for (const button of mobTabs.children) button.setAttribute("aria-pressed", String(button.dataset.view === view));
        mobileAdd.setAttribute("aria-label", "Add model to " + label);
      },
    }));
  }

  const catCol = el("section", { class: "t-pool-col t-pool-catalog", id: "pool-catalog-panel", "aria-label": "Model catalog" },
    el("div", { class: "t-pool-head" },
      el("h2", { class: "section-title", text: "Models" }),
      countEl = el("span", { class: "caption", id: "t-pool-count" })),
    el("p", { class: "caption t-pool-hint", text: "Filter with the page search. Drag into a pool or a job card, or use Add." }),
    catalogBox = el("div", { class: "t-pool-list", id: "t-pool-catalog" }));

  fastEffortSel = el("select", {
    class: "t-pool-fast-effort mono",
    "aria-label": "Effort for fast pool",
    onchange: (ev) => setFastEffort(ev.target.value),
  });
  for (const e of FAST_EFFORTS) fastEffortSel.append(el("option", { value: e, text: e }));
  fastTierNote = el("span", { class: "caption t-pool-tier-note", role: "status", hidden: "hidden" });

  const fastCol = el("section", { class: "t-pool-col t-pool-fast", id: "pool-view-fast", "aria-label": "Fast pool" },
    el("div", { class: "t-pool-head", "data-pool-err": "fast" },
      el("h2", { class: "section-title", text: "Fast pool" }),
      modeTick("fast", "fast"),
      el("label", { class: "t-pool-effort-ctl" },
        el("span", { class: "caption", text: "Effort" }),
        fastEffortSel),
      fastTierNote,
      el("span", { class: "caption", text: "Equal turns, in this order" }), addModelButton("fast")),
    el("p", { class: "caption t-pool-subcap t-fast-effort-cap", text: FAST_EFFORT_CAPTION }),
    fastBox = el("div", { class: "t-pool-drop t-fast-list", id: "pool-fast", "data-pool": "fast" }));

  const poolsRow = el("div", { class: "t-pool-pools" }, fastCol);

  jevBox = el("input", {
    type: "checkbox",
    class: "t-pin-jev",
    "aria-label": "Choose job with Model",
    onchange: (ev) => setJev(Boolean(ev.target.checked)),
  });
  privacyBox = el("p", { class: "caption t-pin-privacy", role: "note", hidden: "hidden", text: JEV_PRIVACY });
  fallbackBox = el("p", { class: "caption t-pin-privacy-fallback", role: "note", hidden: "hidden", text: JEV_FALLBACK });
  defaultSel = el("select", {
    class: "t-pin-default",
    "aria-label": "Default job for pinned tasks that name no job",
    onchange: (ev) => setDefaultJob(ev.target.value),
  });

  const pinnedCol = el("section", { class: "t-pool-col t-pool-pinned", id: "pool-view-pinned", "aria-label": "Pinned jobs" },
    el("div", { class: "t-pool-head", "data-pool-err": "pinned" },
      el("h2", { class: "section-title", text: "Pinned" }),
      modeTick("pinned", "pinned"),
      el("span", {
        class: "caption",
        text: "Job cards · names share one model list · random eligible model runs (skipping recently failed), untried models take over on failure",
      })),
    el("p", { class: "caption t-pool-subcap t-pin-effort-cap", text: PINNED_EFFORT_CAPTION }),
    el("div", { class: "t-pin-controls" },
      el("label", { class: "t-pin-label" }, jevBox, el("span", { text: "Choose job with Model" })),
      privacyBox,
      fallbackBox,
      el("label", { class: "t-pin-label t-pin-default-label" }, el("span", { text: "Default job" }), defaultSel),
      el("a", { class: "caption", href: "#/agents", text: "Default Pinned → Agents & Mail" })),
    pinnedBox = el("div", { class: "t-pin", id: "t-pool-pinned" }));

  editor.append(catCol, poolsRow, pinnedCol);

  usageSegBtns = {};
  const segWrap = el("div", { class: "t-pool-seg", role: "group", "aria-label": "Usage time window" });
  for (const w of USAGE_WINDOWS) {
    const b = el("button", {
      class: "btn sm", type: "button",
      "aria-pressed": String(usageWindow === w.id),
      text: w.label,
      onclick: () => setUsageWindow(w.id),
    });
    usageSegBtns[w.id] = b;
    segWrap.append(b);
  }
  const usageSection = el("section", { class: "t-pool-col t-pool-usage", id: "pool-view-usage", "aria-label": "Usage" },
    el("div", { class: "t-pool-head t-pool-usage-head" },
      el("div", { class: "t-pool-usage-titles" },
        el("h2", { class: "section-title", text: "Usage" }),
        usageCaptionEl = el("span", { class: "caption", id: "t-pool-usage-since", text: "Recorded since —" }),
        usageSummaryEl = el("span", { class: "caption num", id: "t-pool-usage-summary" })),
      segWrap),
    usageBox = el("div", { class: "t-pool-usage-body", id: "t-pool-usage" }));

  const bottom = el("div", { class: "t-pool-bottom" },
    el("section", { class: "t-pool-col", "aria-label": "Unsaved changes" },
      el("div", { class: "t-pool-head" }, el("h2", { class: "section-title", text: "Unsaved changes" })),
      changesBox = el("div", { class: "t-pool-log", id: "t-pool-changes" })),
    el("section", { class: "t-pool-col", "aria-label": "History" },
      el("div", { class: "t-pool-head" },
        el("h2", { class: "section-title", text: "History" }),
        el("span", { class: "caption", text: "saved to config/santawork.json" })),
      histBox = el("div", { class: "t-pool-log", id: "t-pool-history" })));

  const cliGroup = el("div", { class: "t-pool-seg", role: "group", "aria-label": "Backend harness" });
  for (const cli of DEFAULT_CLIS) {
    cliGroup.append(el("button", {
      type: "button", class: "btn", "data-default-cli": cli, text: DEFAULT_CLI_LABELS[cli] || cli,
      disabled: "disabled", "aria-pressed": String(cli === DEFAULT_SWARM_CLI),
      onclick: () => { if (draft && !saving) { draft.default_cli = cli; renderAll(); } },
    }));
  }
  const cliSyncBar = el("div", { class: "t-cli-sync-bar", role: "group", "aria-label": "CLI model lists" },
    el("button", { type: "button", class: "btn sm primary", "data-cli-sync": "all", text: "Auto-Set Pi & Maki Models", onclick: () => syncCliModels(["pi", "maki"]) }),
    el("button", { type: "button", class: "btn sm", "data-cli-sync": "pi", text: "Set Pi Models", onclick: () => syncCliModels(["pi"]) }),
    el("button", { type: "button", class: "btn sm", "data-cli-sync": "maki", text: "Set Maki Models", onclick: () => syncCliModels(["maki"]) }),
    el("span", { class: "caption", text: "Writes active (non-ignored) SantaWork models to ~/.pi/agent/models.json and ~/.config/maki/init.lua for standalone terminal CLI use." }));
  async function syncCliModels(targets) {
    const btns = cliSyncBar.querySelectorAll("button");
    btns.forEach((b) => { b.disabled = true; });
    try {
      const res = await V2.api.post("/api/cli-models/sync", { targets });
      const t = (res && res.targets) || {};
      const part = (cli) => (cli === "pi" ? "Pi" : "Maki") + " (" + ((t[cli] && t[cli].models_count) || 0) + " models)";
      if (rootCtx) rootCtx.toast("Updated " + targets.map(part).join(" & "), { kind: "ok" });
    } catch (e) {
      if (rootCtx) rootCtx.toast((e && e.message) || "CLI model sync failed", { kind: "error" });
    } finally {
      btns.forEach((b) => { b.disabled = false; });
    }
  }
  const cliBar = el("section", { class: "t-harness-panel", "aria-label": "Backend harness" },
    el("div", { class: "t-harness-head" }, el("h2", { class: "section-title", text: "Backend harness" }), cliGroup),
    el("p", { class: "t-harness-desc", text: "Sets the harness for new Dashboard Chat sessions and custom-provider workers. Antigravity, Muse, Claude Subscription, and Codex Subscription workers use their native CLIs." }),
    el("div", { class: "t-harness-warn", role: "status", hidden: "hidden" },
      V2.ui.status("warn", "Pi is not installed on this host")),
    el("div", { class: "t-cli-paths" }, ...["pi", "maki"].map((cli) => el("label", { class: "t-cli-path" },
      el("span", { class: "caption", text: (cli === "pi" ? "Pi" : "Maki") + " binary path" }),
      el("input", {
        type: "text", class: "mono", "data-cli-path": cli, spellcheck: "false", autocomplete: "off", maxlength: "512",
        "aria-label": (cli === "pi" ? "Pi" : "Maki") + " binary path",
        placeholder: "Auto-detect",
        oninput: (ev) => { if (draft && !saving) { draft.cli_paths = { ...cliPathsOf(draft), [cli]: ev.target.value.trim() }; scheduleChrome(); } },
      }),
      el("span", { class: "t-cli-path-status", "data-cli-status": cli })))),
    cliSyncBar);
  poolsSection.append(el("h2", { class: "section-title", text: "Model pools" }), mobTabs, toolbar, benchedNote,
    el("p", { class: "caption t-pool-priority", text: PRIORITY_LINE }), modeReason, editor, usageSection, bottom);
  stickyBar = el("div", { class: "t-pool-sticky-bar", role: "group", "aria-label": "Unsaved pool changes", hidden: "hidden" },
    stickyCount = el("span", { class: "caption num", role: "status" }),
    stickyDiscard = el("button", { class: "btn sm", type: "button", text: "Discard", onclick: discard }),
    stickySave = el("button", { class: "btn sm primary", type: "button", text: "Save", onclick: save }));
  stickyBar.hidden = true;
  wrap.append(cliBar, poolsSection, stickyBar);
  elRoot.append(wrap);

  bindDropZone(fastBox, "fast");

  // page-search drives the catalog filter (shell writes ?q=)
  const search = document.getElementById("page-search");
  if (search) {
    searchListener = () => { renderCatalog(); };
    search.addEventListener("input", searchListener);
  }
  bindLeaveGuard();

  renderStatus();
  bootSkeleton = V2.ui.skeleton(elRoot, 6, "text");
  const boot = async () => {
    try {
      await Promise.all([loadConfig(!isDirty()), loadCatalog(true), loadUsage()]);
      if (stale()) return; // unmount already cancelled this mount's skeleton
      bootSkeleton.cancel();
      bootSkeleton = null;
      elRoot.textContent = "";
      elRoot.append(wrap);
      renderAll();
      renderUsage();
    } catch (e) {
      if (stale()) return;
      bootSkeleton?.cancel();
      bootSkeleton = null;
      elRoot.textContent = "";
      V2.ui.error(elRoot, {
        what: "Couldn't load model pools",
        why: e.message,
        onRetry: () => { unmount(); elRoot.textContent = ""; mount(elRoot, ctx); },
      });
      return;
    }
    // live refresh every 4 s — never clobbers an unsaved draft (loadConfig conflict logic)
    ctx.poll(async () => {
      if (stale()) return;
      await loadConfig(false);
      if (stale()) return;
      await loadCatalog(false);
      if (!stale()) renderAll();
    }, 4000);
    ctx.poll(async () => {
      if (stale()) return;
      await loadUsage();
      if (!stale()) renderUsage();
    }, USAGE_POLL_MS);
  };
  boot();
}

function unmount() {
  mountSeq++;
  bootSkeleton?.cancel();
  bootSkeleton = null;
  clearTimeout(chromeTimer);
  modelDrawer?.close();
  if (searchListener) {
    const search = document.getElementById("page-search");
    if (search) search.removeEventListener("input", searchListener);
    searchListener = null;
  }
  if (navClickOff) { navClickOff(); navClickOff = null; }
  // draft/saved/conflict intentionally kept so returning to #/pool restores the editor
  rootEl = null;
  rootCtx = null;
  benchedNote = null;
  catalogBox = countEl = changesBox = histBox = null;
  statusSlot = saveBtn = discardBtn = resetBtn = null;
  stickyBar = stickyCount = stickySave = stickyDiscard = null;
  fastBox = pinnedBox = null;
  fastEffortSel = fastTierNote = null;
  modeTicks = {};
  modeReason = null;
  jevBox = privacyBox = fallbackBox = defaultSel = null;
  pendingFocus = null;
  usageBox = usageCaptionEl = usageSummaryEl = null;
  usageSegBtns = {};
  usageData = null;
  usageErr = null;
  usageLoading = false;
}

V2.invalidateModelCatalog = () => { catalog = null; };

V2.onProviderModelsIgnored = (providerId, modelIds, meta) => {
  catalog = null;
  const drop = new Set(modelIds || []);
  if (!providerId || !drop.size) return;
  const wasDirty = Boolean(saved && draft && poolDiff(saved, draft).length);
  if (!wasDirty) {
    saved = null;
    draft = null;
    conflict = false;
    return;
  }
  const keep = (m) => !(String((m && m.provider) || "a") === providerId && drop.has(String((m && m.model) || "")));
  const stripState = (st) => {
    if (!st) return;
    const hadFast = (st.fast || []).length > 0;
    st.fast = (st.fast || []).filter(keep);
    if (hadFast && !st.fast.length && Array.isArray(st.enabled) && st.enabled.includes("fast")) {
      st.enabled = st.enabled.filter((mode) => mode !== "fast");
      if (!st.enabled.includes("pinned")) st.enabled.push("pinned");
    }
    if (st.pinned && Array.isArray(st.pinned.cards)) {
      for (const c of st.pinned.cards) c.models = (c.models || []).filter(keep);
    }
  };
  stripState(draft);
  if (saved && meta && meta.prev_config_hash && meta.config_hash && saved.hash === meta.prev_config_hash) {
    stripState(saved);
    saved.hash = meta.config_hash;
  }
};

V2.register({
  id: "pool",
  title: "Models",
  group: "Models",
  keys: "p",
  purpose: "Choose the backend harness for chat and swarm workers, and edit the fast and pinned model pools.",
  mount,
  unmount,
  navMeta() {
    return isDirty() ? Promise.resolve({ text: "unsaved", state: "warn" }) : Promise.resolve({});
  },
});

})();



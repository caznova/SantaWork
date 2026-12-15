/* Tab type: admin-action — review and accept/reject knowledge-gate proposals (write path).
 *
 * Parity with dashboard/static/svc-knowledge.js + dashboard/svc_knowledge.py:
 *   - GET /api/svc/knowledge/overview?days=<1|7|30>[&refresh=1]
 *   - POST /api/svc/knowledge/review  { proposal_id, verdict: "approve"|"reject", note? }
 *
 * Missing helpers implemented locally (without modifying app.js / base.css):
 *   - Local DOM builder h() and store wrapper (app.js keeps el() and store private inside its IIFE).
 *   - Custom queue table controller: V2.ui.table handles j/k/Enter, but Knowledge Gate also requires
 *     single-key `a` (approve focused row) and `r` (reject focused row) while preserving selection,
 *     density persistence (`santa.v2.density.knowledge-queue`), and search/filter reaction to `?q=`.
 *   - Hash query reactivity: app.js bindSearch() updates ctx.params.q via history.pushState without
 *     re-invoking mount(); we listen to input on #page-search and popstate/hashchange to filter live.
 *   - Note on Undo: POST /api/svc/knowledge/review is irreversible (gate_proposals.state becomes
 *     'decided' and memory/skill mutations commit immediately with no revert endpoint in svc_knowledge.py
 *     or worker-memory). Per task spec, Approve acts immediately with a plain toast (no fake Undo).
 */
(function () {
"use strict";

const API_OVERVIEW = "/api/svc/knowledge/overview";
const API_REVIEW = "/api/svc/knowledge/review";
const POLL_MS = 30000;
const DENSITY_KEY = "santa.v2.density.knowledge-queue";

const ACTION_LABELS = {
  auto_approve: { label: "Auto-approved", state: "ok" },
  boss_approve: { label: "Approved by you", state: "ok" },
  auto_reject: { label: "Auto-rejected", state: "error" },
  boss_reject: { label: "Rejected by you", state: "error" },
  queue_for_boss: { label: "Queued for review", state: "warn" },
  require_evidence: { label: "Needs evidence", state: "warn" },
  escalate: { label: "Escalated", state: "warn" },
  undecided: { label: "Waiting (no rule)", state: "idle" },
};

/* ── local helpers (private in app.js) ─────────────────────────────────────── */

function h(tag, attrs) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const k of Object.keys(attrs)) {
      const v = attrs[k];
      if (v == null || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "html") node.innerHTML = v;
      else if (k.slice(0, 2) === "on" && typeof v === "function") node.addEventListener(k.slice(2), v);
      else if (v === true) node.setAttribute(k, "");
      else node.setAttribute(k, String(v));
    }
  }
  for (let i = 2; i < arguments.length; i++) {
    const c = arguments[i];
    if (c == null || c === false) continue;
    if (Array.isArray(c)) {
      for (const item of c) {
        if (item != null && item !== false) {
          node.append(item.nodeType ? item : document.createTextNode(String(item)));
        }
      }
    } else {
      node.append(c.nodeType ? c : document.createTextNode(String(c)));
    }
  }
  return node;
}

const localStore = {
  mem: {},
  get(k) {
    try { return localStorage.getItem(k) ?? this.mem[k] ?? null; }
    catch { return this.mem[k] ?? null; }
  },
  set(k, v) {
    this.mem[k] = v;
    try { localStorage.setItem(k, v); } catch { /* ignore */ }
  },
};

function provenance(item) {
  const raw = item.attestation || {}, summary = item.attestation_summary || {};
  const kind = summary.kind || raw.kind || (typeof raw === "string" ? raw : null);
  const actor_effective = summary.actor_effective || item.actor_kind_effective || raw.actor_effective;
  const actor_claimed = summary.actor_claimed || item.actor_kind_claimed || raw.actor_claimed;
  return { kind: ["human_typed", "hook_attested"].includes(kind) ? kind : "unattested", actor_effective, actor_claimed,
    downgraded: summary.downgraded || (actor_effective && actor_claimed && actor_effective !== actor_claimed),
    run_id: summary.run_id || raw.run_id || item.run_id, project: summary.project || raw.project || item.project,
    checks: item.checks ?? raw.checks };
}

function attestationBadge(item) {
  const p = provenance(item);
  const badge = V2.ui.status(p.kind === "unattested" ? "warn" : "ok", p.kind.replace("_", "-"));
  badge.title = { human_typed: "Verified human prompt", hook_attested: "Verified tool hook", unattested: "No verified attestation" }[p.kind];
  return h("div", {}, badge, p.downgraded && p.actor_claimed && p.actor_effective
    ? V2.ui.status("warn", `claimed ${p.actor_claimed} → effective ${p.actor_effective}`) : null);
}

function copyText(text, ctx, label) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(
      () => ctx.toast("Copied " + (label || text), { kind: "ok" }),
      () => ctx.toast("Could not copy to clipboard", { kind: "error" })
    );
  } else {
    ctx.toast("Clipboard unavailable", { kind: "error" });
  }
}

/* ── navMeta cache so sidebar badge shares recent overview data ────────────── */

let lastMetaCount = null;
let lastMetaTs = 0;

function updateSidebarBadge(count) {
  lastMetaCount = count;
  lastMetaTs = Date.now();
  const slot = document.querySelector('[data-nav-meta="knowledge"]');
  if (!slot) return;
  slot.textContent = "";
  if (count == null) return;
  slot.append(V2.ui.status(count > 0 ? "warn" : "ok", String(count)));
}

/* ── tab state ─────────────────────────────────────────────────────────────── */

let activeCleanup = null;

V2.register({
  id: "knowledge",
  title: "Knowledge gate",
  group: "Knowledge",
  keys: "k",
  purpose: "Screen, approve, or reject memory and skill proposals before they enter the library.",

  navMeta(shared) {
    if (lastMetaCount !== null && Date.now() - lastMetaTs < 10000) {
      return Promise.resolve({
        text: String(lastMetaCount),
        state: lastMetaCount > 0 ? "warn" : "ok",
      });
    }
    const get = shared?.get || V2.api.get;
    return get(API_OVERVIEW, { days: 1 }).then((d) => {
      const hasErr = d && d.errors && d.errors.queue;
      if (hasErr && (!d.queue || !d.queue.length)) {
        return { text: "down", state: "error" };
      }
      const n = (d && Array.isArray(d.queue)) ? d.queue.length : 0;
      lastMetaCount = n;
      lastMetaTs = Date.now();
      return { text: String(n), state: n > 0 ? "warn" : "ok" };
    }).catch(() => ({ text: "offline", state: "error" }));
  },

  unmount() {
    if (activeCleanup) {
      activeCleanup();
      activeCleanup = null;
    }
  },

  mount(el, ctx) {
    if (activeCleanup) {
      activeCleanup();
      activeCleanup = null;
    }

    el.classList.add("t-knowledge");

    const state = {
      data: null,
      lastCheckedTs: null,
      loading: false,
      days: parseDays(ctx.params.days),
      view: parseView(ctx.params.view),
      actor: ctx.params.actor || "all",
      target: ctx.params.target || "all",
      tag: ctx.params.tag || "all",
      q: ctx.params.q || "",
      sort: parseSort(ctx.params.sort),
      selected: new Set(),
      focusedId: null,
      busyIds: new Set(),
      drawerApi: null,
      drawerProposalId: null,
    };

    /* ── Page header actions (window selector + Refresh) ─────────────────── */
    ctx.actions.textContent = "";
    const daysSelect = h("select", {
      class: "kg-window-select",
      "aria-label": "Report time window",
      onchange: (ev) => {
        state.days = parseDays(ev.target.value);
        ctx.setParams({ days: state.days === 7 ? null : String(state.days) });
        fetchOverview(true);
      },
    },
      h("option", { value: "1", selected: state.days === 1 ? "selected" : null, text: "Window: 24 h" }),
      h("option", { value: "7", selected: state.days === 7 ? "selected" : null, text: "Window: 7 days" }),
      h("option", { value: "30", selected: state.days === 30 ? "selected" : null, text: "Window: 30 days" })
    );

    const refreshBtn = h("button", {
      type: "button",
      class: "btn",
      onclick: () => fetchOverview(true),
      text: "Refresh",
    });
    ctx.actions.append(daysSelect, refreshBtn);

    /* ── Main DOM regions ────────────────────────────────────────────────── */
    const root = h("div", { class: "kg-layout" });
    const partialAlertSlot = h("div", { class: "kg-partial-slot" });
    const kpiSlot = h("div", { class: "kg-kpi-slot" });
    const subnavSlot = h("div", { class: "kg-subnav-slot" });
    const bodySlot = h("div", { class: "kg-body-slot" });

    root.append(partialAlertSlot, kpiSlot, subnavSlot, bodySlot);
    el.append(root);

    let sk = V2.ui.skeleton(bodySlot, 6, "table");

    /* ── Search input & URL listener ─────────────────────────────────────── */
    const searchInput = document.getElementById("page-search");
    let searchDebounce = null;
    const onSearchInput = () => {
      clearTimeout(searchDebounce);
      searchDebounce = setTimeout(() => {
        const nextQ = (searchInput && searchInput.value) || "";
        if (state.q !== nextQ) {
          state.q = nextQ;
          renderContent();
        }
      }, 120);
    };
    if (searchInput) searchInput.addEventListener("input", onSearchInput);

    const onPopState = () => {
      if (!document.body.contains(root)) return;
      state.q = ctx.params.q || (searchInput ? searchInput.value : "");
      state.actor = ctx.params.actor || "all";
      state.target = ctx.params.target || "all";
      state.tag = ctx.params.tag || "all";
      state.view = parseView(ctx.params.view);
      renderAll();
    };
    window.addEventListener("popstate", onPopState);

    activeCleanup = () => {
      sk.cancel();
      clearTimeout(searchDebounce);
      if (searchInput) searchInput.removeEventListener("input", onSearchInput);
      window.removeEventListener("popstate", onPopState);
      if (state.drawerApi) {
        const d = state.drawerApi;
        state.drawerApi = null;
        d.close();
      }
      el.classList.remove("t-knowledge");
    };

    /* ── Data fetching ───────────────────────────────────────────────────── */

    async function fetchOverview(forceRefresh) {
      if (state.loading) return;
      state.loading = true;
      refreshBtn.disabled = true;
      try {
        const query = { days: state.days };
        if (forceRefresh) query.refresh = "1";
        const data = await V2.api.get(API_OVERVIEW, query);
        sk.cancel();
        state.data = data;
        state.lastCheckedTs = Date.now() / 1000;

        // Prune selections that are no longer in the queue
        const validIds = new Set(((data && data.queue) || []).map((item) => item.proposal_id));
        for (const id of Array.from(state.selected)) {
          if (!validIds.has(id)) state.selected.delete(id);
        }

        const hasQueueErr = Boolean(data && data.errors && data.errors.queue);
        if (!hasQueueErr) {
          updateSidebarBadge(validIds.size);
        }
        ctx.setFreshness(state.lastCheckedTs, { stale: Boolean(data && data.status === "partial" && hasQueueErr) });
        renderAll();

        // Deep-link drawer open if ?id=kp_... is in URL params
        if (ctx.params.id && !state.drawerApi) {
          const match = ((data && data.queue) || []).find((i) => i.proposal_id === ctx.params.id)
            || (((data && data.report && data.report.recent) || []).find((i) => i.proposal_id === ctx.params.id));
          if (match) openProposalDrawer(match);
        }
      } catch (err) {
        sk.cancel();
        if (!state.data) {
          renderFatalError(err);
        } else {
          ctx.setFreshness(state.lastCheckedTs || (Date.now() / 1000), { stale: true });
          renderPartialBanner(err.message);
        }
      } finally {
        state.loading = false;
        refreshBtn.disabled = false;
      }
    }

    ctx.poll(() => fetchOverview(false), POLL_MS);

    /* ── Error & Partial states ──────────────────────────────────────────── */

    function renderFatalError(err) {
      partialAlertSlot.textContent = "";
      kpiSlot.textContent = "";
      subnavSlot.textContent = "";
      bodySlot.textContent = "";
      const isDown = err && (err.status === 502 || err.status === 503 || err.status === 0);
      V2.ui.error(bodySlot, {
        what: isDown ? "Knowledge Gate service is unavailable" : "Couldn't load Knowledge Gate",
        why: (err && err.message) || "Gateway request failed",
        onRetry: () => {
          bodySlot.textContent = "";
          sk = V2.ui.skeleton(bodySlot, 6, "table");
          fetchOverview(true);
        },
      });
    }

    function renderPartialBanner(extraError) {
      partialAlertSlot.textContent = "";
      const d = state.data;
      const errs = Object.entries((d && d.errors) || {});
      const rulesErr = d && d.rules && d.rules.file_error;
      if (!errs.length && !rulesErr && !extraError) return;

      const list = [];
      for (const [k, v] of errs) list.push(k + ": " + v);
      if (rulesErr) list.push("rules file: " + rulesErr);
      if (extraError) list.push("refresh: " + extraError);

      // If all 3 backend jobs failed and we have no cached queue or report total, show full service down state
      if (errs.length >= 3 && (!d.queue || !d.queue.length) && (!d.report || d.report.total == null)) {
        bodySlot.textContent = "";
        V2.ui.error(bodySlot, {
          what: "Worker-memory gateway is unreachable",
          why: list.join(" · "),
          onRetry: () => fetchOverview(true),
        });
        return;
      }

      const banner = h("div", { class: "kg-alert", role: "alert" },
        V2.ui.status("warn", "Degraded"),
        h("div", { class: "kg-alert-body" },
          h("strong", { text: "Some gate endpoints returned an error. " }),
          h("span", { text: list.join(" · ") })
        ),
        h("button", { type: "button", class: "btn sm", onclick: () => fetchOverview(true), text: "Retry" })
      );
      partialAlertSlot.append(banner);
    }

    /* ── Render orchestration ────────────────────────────────────────────── */

    function renderAll() {
      if (!state.data) return;
      renderPartialBanner();
      renderKpiStrip();
      renderSubnav();
      renderContent();
    }

    function renderKpiStrip() {
      kpiSlot.textContent = "";
      const d = state.data || {};
      const q = d.queue || [];
      const rep = d.report || {};
      const act = rep.by_action || {};
      const byState = rep.by_state || {};

      const windowLabel = state.days === 1 ? "last 24 h" : "last " + state.days + " days";
      const approvedCount = (act.auto_approve || 0) + (act.boss_approve || 0);
      const rejectedCount = (act.auto_reject || 0) + (act.boss_reject || 0);
      const mergedCount = byState.merged || 0;

      const items = [
        {
          label: "Waiting for review",
          val: V2.fmt.num(q.length),
          status: V2.ui.status(q.length > 0 ? "warn" : "ok", q.length > 0 ? "Needs decision" : "Queue clear"),
          meta: "14-day review window",
        },
        {
          label: "Screened",
          val: V2.fmt.num(rep.total != null ? rep.total : 0),
          meta: windowLabel,
        },
        {
          label: "Approved",
          val: V2.fmt.num(approvedCount),
          meta: V2.fmt.num(act.auto_approve || 0) + " auto · " + V2.fmt.num(act.boss_approve || 0) + " by you",
        },
        {
          label: "Rejected",
          val: V2.fmt.num(rejectedCount),
          meta: V2.fmt.num(act.auto_reject || 0) + " auto · " + V2.fmt.num(act.boss_reject || 0) + " by you",
        },
        {
          label: "Merged duplicates",
          val: V2.fmt.num(mergedCount),
          meta: "Corroborated waiting items",
        },
      ];

      const strip = h("div", { class: "kg-kpi-strip", role: "region", "aria-label": "Gate summary metrics" });
      for (const it of items) {
        strip.append(
          h("div", { class: "kg-kpi-cell" },
            h("div", { class: "kg-kpi-top" },
              h("span", { class: "kg-kpi-label", text: it.label }),
              it.status || null
            ),
            h("div", { class: "kpi-value", text: it.val }),
            h("div", { class: "caption", text: it.meta })
          )
        );
      }
      kpiSlot.append(strip);
    }

    function renderSubnav() {
      subnavSlot.textContent = "";
      const d = state.data || {};
      const qCount = (d.queue || []).length;
      const recentCount = ((d.report && d.report.recent) || []).length;
      const rulesVer = d.rules && d.rules.version != null ? "v" + d.rules.version : "";

      const tabs = [
        { id: "queue", label: "Review queue", count: V2.fmt.num(qCount), warn: qCount > 0 },
        { id: "history", label: "History & report", count: V2.fmt.num(recentCount) },
        { id: "rules", label: "Rules in force", count: rulesVer },
      ];

      const nav = h("div", { class: "kg-subnav", role: "tablist", "aria-label": "Knowledge gate views" });
      for (const t of tabs) {
        const active = state.view === t.id;
        const btn = h("button", {
          type: "button",
          role: "tab",
          class: "kg-subtab" + (active ? " is-active" : ""),
          "aria-selected": active ? "true" : "false",
          onclick: () => {
            state.view = t.id;
            ctx.setParams({ view: t.id === "queue" ? null : t.id });
            renderSubnav();
            renderContent();
          },
        },
          h("span", { text: t.label }),
          t.count ? h("span", { class: "kg-subtab-count num" + (t.warn ? " is-warn" : ""), text: t.count }) : null
        );
        nav.append(btn);
      }

      const hint = h("div", { class: "kg-kbd-hint caption" },
        "Keys: ",
        h("kbd", { text: "j" }), "/", h("kbd", { text: "k" }), " move · ",
        h("kbd", { text: "a" }), " approve · ",
        h("kbd", { text: "r" }), " reject · ",
        h("kbd", { text: "Enter" }), " details"
      );

      const bar = h("div", { class: "kg-subnav-bar" }, nav, state.view === "queue" ? hint : null);
      subnavSlot.append(bar);
    }

    function renderContent() {
      bodySlot.textContent = "";
      if (!state.data) return;
      if (state.view === "history") {
        renderHistoryView(bodySlot);
      } else if (state.view === "rules") {
        renderRulesView(bodySlot);
      } else {
        renderQueueView(bodySlot);
      }
    }

    /* ── 1. Review Queue View (Primary Admin-Action Queue) ───────────────── */

    function renderQueueView(container) {
      const d = state.data || {};
      if (d.errors && d.errors.queue && (!d.queue || !d.queue.length)) {
        V2.ui.error(container, {
          what: "Couldn't load the review queue",
          why: d.errors.queue,
          onRetry: () => fetchOverview(true),
        });
        return;
      }

      const rawQueue = d.queue || [];

      // First-use / cleared empty queue state
      if (rawQueue.length === 0) {
        const checkedStr = state.lastCheckedTs
          ? "Last checked " + V2.fmt.rel(state.lastCheckedTs) + " (" + V2.fmt.abs(state.lastCheckedTs) + ")."
          : "Just checked.";
        const emptyBox = V2.ui.empty(container, {
          title: "Nothing waiting for review",
          body: "All memory and skill proposals have been screened. " + checkedStr,
          actionLabel: "Check now",
          onAction: () => fetchOverview(true),
        });
        if (state.lastCheckedTs) {
          emptyBox.setAttribute("data-last-checked", V2.fmt.abs(state.lastCheckedTs));
        }
        return;
      }

      // Compute facet counts from rawQueue
      const actors = new Map();
      const targets = new Map();
      const tags = new Map();
      for (const item of rawQueue) {
        const a = item.actor || "unknown";
        actors.set(a, (actors.get(a) || 0) + 1);
        const t = item.target || "memory";
        targets.set(t, (targets.get(t) || 0) + 1);
        for (const tg of item.tags || []) {
          tags.set(tg, (tags.get(tg) || 0) + 1);
        }
      }

      // Filter bar
      const filterBar = h("div", { class: "kg-filterbar" });

      const actorSelect = h("select", {
        "aria-label": "Filter by actor",
        onchange: (ev) => {
          state.actor = ev.target.value;
          ctx.setParams({ actor: state.actor === "all" ? null : state.actor });
          renderContent();
        },
      },
        h("option", { value: "all", selected: state.actor === "all" ? "selected" : null, text: "All actors (" + rawQueue.length + ")" }),
        ["boss_human", "boss_model", "subagent", "swarm", "worker", "sync", "import", "boss_ui", "unattested"]
          .filter((a) => actors.has(a) || state.actor === a)
          .map((a) => h("option", {
            value: a,
            selected: state.actor === a ? "selected" : null,
            text: a + " (" + (actors.get(a) || 0) + ")",
          }))
      );

      const targetSelect = h("select", {
        "aria-label": "Filter by target",
        onchange: (ev) => {
          state.target = ev.target.value;
          ctx.setParams({ target: state.target === "all" ? null : state.target });
          renderContent();
        },
      },
        h("option", { value: "all", selected: state.target === "all" ? "selected" : null, text: "All targets (" + rawQueue.length + ")" }),
        ["memory", "skill"]
          .filter((t) => targets.has(t) || state.target === t)
          .map((t) => h("option", {
            value: t,
            selected: state.target === t ? "selected" : null,
            text: t + " (" + (targets.get(t) || 0) + ")",
          }))
      );

      const tagOptions = Array.from(tags.keys()).sort();
      const tagSelect = h("select", {
        "aria-label": "Filter by S1/S2 tag",
        onchange: (ev) => {
          state.tag = ev.target.value;
          ctx.setParams({ tag: state.tag === "all" ? null : state.tag });
          renderContent();
        },
      },
        h("option", { value: "all", selected: state.tag === "all" ? "selected" : null, text: "All S1/S2 tags" }),
        tagOptions.map((tg) => h("option", {
          value: tg,
          selected: state.tag === tg ? "selected" : null,
          text: tg + " (" + (tags.get(tg) || 0) + ")",
        }))
      );

      filterBar.append(actorSelect, targetSelect, tagSelect);

      // Active filter chips
      const chipsSlot = h("div", { class: "v2-chips" });
      const activeChips = [];
      if (state.actor !== "all") activeChips.push({ key: "actor", label: "Actor: " + state.actor });
      if (state.target !== "all") activeChips.push({ key: "target", label: "Target: " + state.target });
      if (state.tag !== "all") activeChips.push({ key: "tag", label: "Tag: " + state.tag });
      if (state.q.trim()) activeChips.push({ key: "q", label: "Search: \"" + state.q.trim() + "\"" });

      if (activeChips.length) {
        V2.ui.chips(
          chipsSlot,
          activeChips,
          (key) => {
            if (key === "actor") { state.actor = "all"; ctx.setParams({ actor: null }); }
            else if (key === "target") { state.target = "all"; ctx.setParams({ target: null }); }
            else if (key === "tag") { state.tag = "all"; ctx.setParams({ tag: null }); }
            else if (key === "q") { state.q = ""; ctx.setParams({ q: null }); }
            renderContent();
          },
          () => {
            state.actor = "all";
            state.target = "all";
            state.tag = "all";
            state.q = "";
            ctx.setParams({ actor: null, target: null, tag: null, q: null });
            renderContent();
          }
        );
      }

      // Apply filters
      const qLower = state.q.trim().toLowerCase();
      const filtered = rawQueue.filter((item) => {
        if (state.actor !== "all" && item.actor !== state.actor) return false;
        if (state.target !== "all" && item.target !== state.target) return false;
        if (state.tag !== "all" && !(item.tags || []).includes(state.tag)) return false;
        if (qLower) {
          const hay = [
            item.proposal_id,
            item.text,
            item.actor,
            item.project,
            item.scope,
            item.op,
            item.target,
            item.kind,
            item.why,
            item.rule_id,
            item.source_path,
            ...(item.tags || []),
          ].filter(Boolean).join(" ").toLowerCase();
          if (!hay.includes(qLower)) return false;
        }
        return true;
      });

      // Apply sort
      const sorted = sortQueue(filtered, state.sort);

      const countSpan = h("span", {
        class: "kg-result-count secondary num",
        text: "Showing " + V2.fmt.num(sorted.length) + " of " + V2.fmt.num(rawQueue.length) + " waiting",
      });
      filterBar.append(countSpan);
      container.append(filterBar);
      if (activeChips.length) container.append(chipsSlot);

      // No results after filtering
      if (sorted.length === 0) {
        const filterNames = activeChips.map((c) => c.label).join(", ");
        V2.ui.empty(container, {
          title: "No proposals match current filters",
          body: "Filtered out by " + (filterNames || "current query") + ".",
          actionLabel: "Clear filters",
          onAction: () => {
            state.actor = "all";
            state.target = "all";
            state.tag = "all";
            state.q = "";
            ctx.setParams({ actor: null, target: null, tag: null, q: null });
            renderContent();
          },
        });
        return;
      }

      // Render Queue Table with Bulk Bar & Keyboard Navigation
      renderQueueTable(container, sorted, rawQueue);
    }

    function renderQueueTable(container, rows, allRows) {
      const density = localStore.get(DENSITY_KEY) || "regular";

      // Table bar: bulk action bar (left, hidden until ≥1 selected) + density toggle (right)
      const tableBar = h("div", { class: "v2-tablebar" });
      const bulkBar = h("div", { class: "v2-bulk", hidden: true });
      const barRight = h("div", { class: "kg-tablebar-right" });

      const densityBtn = h("button", {
        type: "button",
        class: "btn ghost sm",
        text: density.charAt(0).toUpperCase() + density.slice(1) + " ▾",
      });
      densityBtn.addEventListener("click", () => {
        V2.ui.menu(densityBtn, ["compact", "regular", "relaxed"].map((d) => ({
          label: d.charAt(0).toUpperCase() + d.slice(1),
          checked: d === (localStore.get(DENSITY_KEY) || "regular"),
          onSelect() {
            localStore.set(DENSITY_KEY, d);
            renderContent();
          },
        })));
      });
      barRight.append(densityBtn);
      tableBar.append(bulkBar, barRight);

      const wrap = h("div", { class: "v2-table-wrap kg-queue-wrap" });
      const table = h("table", {
        class: "v2-table kg-queue-table",
        "data-density": density,
        "aria-label": "Pending knowledge gate proposals",
      });
      const thead = h("thead");
      const tbody = h("tbody");
      table.append(thead, tbody);
      wrap.append(table);
      container.append(tableBar, wrap);

      // Header row
      const headCheck = h("input", {
        type: "checkbox",
        "aria-label": "Select all visible proposals",
        onchange: () => {
          if (headCheck.checked) {
            for (const r of rows) state.selected.add(r.proposal_id);
          } else {
            for (const r of rows) state.selected.delete(r.proposal_id);
          }
          syncTableSelection();
        },
      });

      const columns = [
        { key: "text", label: "Proposal", sortable: true },
        { key: "actor", label: "Actor", sortable: true, width: "120px" },
        { key: "project", label: "Scope / project", sortable: true, width: "148px" },
        { key: "kind", label: "Kind", sortable: true, width: "128px" },
        { key: "why", label: "Why held", sortable: false, width: "220px" },
        { key: "received_at", label: "Created", sortable: true, align: "right", width: "110px" },
      ];

      const htr = h("tr", {}, h("th", { class: "col-check" }, headCheck));
      for (const col of columns) {
        const isSorted = state.sort.key === col.key;
        const th = h("th", {
          class: col.align === "right" ? "num" : "",
          style: col.width ? "width:" + col.width : null,
          scope: "col",
          "aria-sort": col.sortable ? (isSorted ? (state.sort.dir === "asc" ? "ascending" : "descending") : "none") : null,
        });
        if (col.sortable) {
          th.append(
            h("button", {
              type: "button",
              class: "th-sort",
              onclick: () => {
                const nextDir = isSorted && state.sort.dir === "desc" ? "asc" : "desc";
                state.sort = { key: col.key, dir: nextDir };
                ctx.setParams({ sort: col.key === "received_at" && nextDir === "desc" ? null : col.key + ":" + nextDir });
                renderContent();
              },
            },
              h("span", { text: col.label }),
              h("span", { class: "chev", "aria-hidden": "true", text: isSorted ? (state.sort.dir === "asc" ? "↑" : "↓") : "" })
            )
          );
        } else {
          th.append(h("span", { text: col.label }));
        }
        htr.append(th);
      }
      htr.append(h("th", { class: "col-actions" }, h("span", { class: "sr-only", text: "Actions" })));
      thead.append(htr);

      // Body rows
      const rowById = new Map();
      for (const item of rows) {
        const id = item.proposal_id;
        rowById.set(id, item);
        const isBusy = state.busyIds.has(id);

        const cb = h("input", {
          type: "checkbox",
          "aria-label": "Select proposal " + id,
          disabled: isBusy ? "disabled" : null,
          onchange: (ev) => {
            ev.stopPropagation();
            if (cb.checked) state.selected.add(id);
            else state.selected.delete(id);
            syncTableSelection();
          },
        });
        cb.checked = state.selected.has(id);

        // Proposal primary cell: text + ID + corroborations (merged-into count) + source path / target_ref
        const propCell = h("td", { class: "kg-col-proposal" });
        const titleRow = h("div", { class: "kg-prop-main" },
          h("span", { class: "kg-prop-text", title: item.text || "", text: item.text || "(empty)" })
        );
        const subRow = h("div", { class: "kg-prop-sub caption" },
          h("code", { class: "mono kg-prop-id", text: id }),
          item.corroborations > 0
            ? h("span", {
                class: "kg-corroboration-chip num",
                title: item.corroborations + " duplicate proposal(s) merged into this item",
                text: "+" + V2.fmt.num(item.corroborations) + " merged",
              })
            : null,
          item.mem_id
            ? h("span", { class: "mono", text: "mem:" + item.mem_id })
            : null,
          item.target_ref && item.target_ref.id
            ? h("span", { class: "mono", text: "→ " + item.target_ref.id })
            : null,
          item.source_path
            ? h("span", { class: "mono kg-prop-path", title: item.source_path, text: item.source_path })
            : null
        );
        propCell.append(titleRow, subRow);

        // Actor cell
        const actorCell = h("td", {},
          h("span", { class: "kg-actor-badge mono", "data-actor": item.actor || "unknown", text: item.actor || "unknown" })
        );

        actorCell.append(attestationBadge(item));

        // Scope / Project cell
        const scopeStr = item.scope || (item.target === "skill" ? "skill" : "project");
        const projStr = item.project || "default";
        const scopeCell = h("td", {},
          h("div", { class: "kg-scope-main mono", text: projStr }),
          h("div", { class: "caption", text: scopeStr })
        );

        // Kind / Op cell
        const kindCell = h("td", {},
          h("span", { class: "kg-op-kind mono", text: (item.op || "new") + " " + (item.target || "memory") + "/" + (item.kind || "fact") })
        );

        // Why held + tags cell
        const whyCell = h("td", { class: "kg-col-why" });
        whyCell.append(h("div", { class: "kg-why-text", title: item.why || "", text: item.why || "Queued for review" }));
        if (item.tags && item.tags.length) {
          const tagWrap = h("div", { class: "kg-tag-list" });
          for (const tg of item.tags) {
            tagWrap.append(h("span", { class: "kg-tag mono", text: tg }));
          }
          whyCell.append(tagWrap);
        }

        // Created cell
        const createdCell = h("td", {
          class: "num",
          title: V2.fmt.abs(item.received_at),
          text: V2.fmt.rel(item.received_at),
        });

        // Row actions (Approve / Reject / Details)
        const approveBtn = h("button", {
          type: "button",
          class: "row-action kg-btn-approve",
          disabled: isBusy ? "disabled" : null,
          "aria-label": "Approve proposal " + id,
          onclick: (ev) => {
            ev.stopPropagation();
            reviewSingle(item, "approve", "");
          },
          text: isBusy ? "Working…" : "Approve",
        });

        const rejectBtn = h("button", {
          type: "button",
          class: "row-action danger",
          disabled: isBusy ? "disabled" : null,
          "aria-label": "Reject proposal " + id,
          onclick: (ev) => {
            ev.stopPropagation();
            reviewSingle(item, "reject", "");
          },
          text: "Reject",
        });

        const detailBtn = h("button", {
          type: "button",
          class: "row-action",
          "aria-label": "Inspect proposal " + id,
          onclick: (ev) => {
            ev.stopPropagation();
            openProposalDrawer(item);
          },
          text: "Details",
        });

        const actionsCell = h("td", { class: "col-actions" },
          h("span", { class: "row-actions" }, approveBtn, rejectBtn, detailBtn)
        );

        const tr = h("tr", {
          tabindex: "0",
          "data-key": id,
          "aria-selected": state.selected.has(id) ? "true" : null,
          onfocus: () => { state.focusedId = id; },
          onclick: (ev) => {
            if (ev.target.closest("button, input, a")) return;
            openProposalDrawer(item);
          },
        },
          h("td", { class: "col-check", onclick: (ev) => ev.stopPropagation() }, cb),
          propCell,
          actorCell,
          scopeCell,
          kindCell,
          whyCell,
          createdCell,
          actionsCell
        );

        tbody.append(tr);
      }

      // Keyboard navigation on table wrapper: j/k move, Enter opens drawer, a approves, r rejects, x/Space toggles select
      wrap.addEventListener("keydown", (ev) => {
        if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
        const tag = ev.target && ev.target.tagName;
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;

        const trs = Array.from(tbody.querySelectorAll("tr"));
        if (!trs.length) return;
        const activeTr = document.activeElement && document.activeElement.closest("tr");
        let idx = activeTr ? trs.indexOf(activeTr) : -1;

        if (ev.key === "j" || ev.key === "ArrowDown") {
          ev.preventDefault();
          const next = Math.min(trs.length - 1, idx + 1);
          trs[next].focus();
          trs[next].scrollIntoView({ block: "nearest" });
          return;
        }
        if (ev.key === "k" || ev.key === "ArrowUp") {
          ev.preventDefault();
          const prev = Math.max(0, idx <= 0 ? 0 : idx - 1);
          trs[prev].focus();
          trs[prev].scrollIntoView({ block: "nearest" });
          return;
        }

        if (idx < 0) return;
        const key = trs[idx].dataset.key;
        const item = rowById.get(key);
        if (!item) return;

        if (ev.key === "Enter" && tag !== "BUTTON") {
          ev.preventDefault();
          openProposalDrawer(item);
        } else if (ev.key === "a" && tag !== "BUTTON") {
          ev.preventDefault();
          reviewSingle(item, "approve", "", idx, rows);
        } else if (ev.key === "r" && tag !== "BUTTON") {
          ev.preventDefault();
          reviewSingle(item, "reject", "", idx, rows);
        } else if ((ev.key === "x" || ev.key === " ") && tag !== "BUTTON") {
          ev.preventDefault();
          if (state.selected.has(key)) state.selected.delete(key);
          else state.selected.add(key);
          syncTableSelection();
        }
      });

      function syncTableSelection() {
        const trs = Array.from(tbody.querySelectorAll("tr"));
        for (const tr of trs) {
          const k = tr.dataset.key;
          const cb = tr.querySelector('input[type="checkbox"]');
          const isSel = state.selected.has(k);
          if (cb) cb.checked = isSel;
          if (isSel) tr.setAttribute("aria-selected", "true");
          else tr.removeAttribute("aria-selected");
        }
        const visibleSelected = rows.filter((r) => state.selected.has(r.proposal_id));
        headCheck.checked = rows.length > 0 && visibleSelected.length === rows.length;
        headCheck.indeterminate = visibleSelected.length > 0 && visibleSelected.length < rows.length;

        const allSelectedItems = allRows.filter((r) => state.selected.has(r.proposal_id));
        const count = allSelectedItems.length;
        bulkBar.textContent = "";
        if (count > 0) {
          bulkBar.hidden = false;
          bulkBar.append(
            h("span", { class: "v2-bulk-count", text: V2.fmt.num(count) + " selected" }),
            h("button", {
              type: "button",
              class: "btn sm primary",
              onclick: () => reviewBulk(allSelectedItems, "approve"),
              text: "Approve " + V2.fmt.num(count),
            }),
            h("button", {
              type: "button",
              class: "btn sm danger",
              onclick: () => reviewBulk(allSelectedItems, "reject"),
              text: "Reject " + V2.fmt.num(count),
            }),
            h("button", {
              type: "button",
              class: "btn ghost sm",
              onclick: () => {
                state.selected.clear();
                syncTableSelection();
              },
              text: "Clear",
            })
          );
        } else {
          bulkBar.hidden = true;
        }
      }

      syncTableSelection();

      // Restore keyboard focus if a row was focused before re-render
      if (state.focusedId) {
        const targetTr = tbody.querySelector('tr[data-key="' + CSS.escape(state.focusedId) + '"]');
        if (targetTr) targetTr.focus({ preventScroll: true });
      }
    }

    /* ── Review actions (single & bulk) ──────────────────────────────────── */

    async function reviewSingle(item, verdict, note, focusedIdx, currentRows) {
      const id = item.proposal_id;
      if (state.busyIds.has(id)) return;

      // Advance focus to next neighbour so rapid j/k + a/r triage stays keyboard-continuous
      if (typeof focusedIdx === "number" && Array.isArray(currentRows)) {
        const nextItem = currentRows[focusedIdx + 1] || currentRows[focusedIdx - 1];
        state.focusedId = nextItem ? nextItem.proposal_id : null;
      }

      state.busyIds.add(id);
      renderContent();

      try {
        const payload = { proposal_id: id, verdict };
        if (note && note.trim()) payload.note = note.trim();
        const res = await V2.api.post(API_REVIEW, payload);

        state.busyIds.delete(id);
        state.selected.delete(id);
        if (state.data && Array.isArray(state.data.queue)) {
          state.data.queue = state.data.queue.filter((q) => q.proposal_id !== id);
          updateSidebarBadge(state.data.queue.length);
        }

        // Backend /api/svc/knowledge/review commits immediately with no revert endpoint:
        // show a plain toast (no Undo button per task specification).
        const outcome = (res && res.outcome) || (verdict === "approve" ? "approved" : "rejected");
        const memSuffix = res && res.mem_id ? " (" + res.mem_id + ")" : "";
        ctx.toast(
          (verdict === "approve" ? "Approved " : "Rejected ") + id + " — " + outcome + memSuffix,
          { kind: "ok" }
        );

        if (state.drawerApi && state.drawerProposalId === id) {
          state.drawerApi.close();
        }

        renderAll();
        fetchOverview(true);
      } catch (err) {
        state.busyIds.delete(id);
        ctx.toast("Failed to " + verdict + " " + id + ": " + err.message, { kind: "error" });
        renderContent();
      }
    }

    async function reviewBulk(items, verdict) {
      if (!items || !items.length) return;
      const n = items.length;

      // Confirm only when rejecting 2+ items, with outcome-labelled buttons per task spec
      if (verdict === "reject" && n >= 2) {
        const confirmed = await ctx.confirm({
          title: "Reject " + V2.fmt.num(n) + " proposals?",
          body: "Rejected proposals are discarded and recorded as boss_reject in the gate audit trail. This cannot be undone.",
          confirmLabel: "Reject " + V2.fmt.num(n) + " proposals",
          cancelLabel: "Keep in queue",
          danger: true,
        });
        if (!confirmed) return;
      }

      for (const it of items) state.busyIds.add(it.proposal_id);
      renderContent();

      let okCount = 0;
      let failCount = 0;
      let lastErr = "";

      for (const it of items) {
        try {
          await V2.api.post(API_REVIEW, { proposal_id: it.proposal_id, verdict });
          okCount += 1;
          state.selected.delete(it.proposal_id);
          if (state.data && Array.isArray(state.data.queue)) {
            state.data.queue = state.data.queue.filter((q) => q.proposal_id !== it.proposal_id);
          }
        } catch (err) {
          failCount += 1;
          lastErr = err.message;
        } finally {
          state.busyIds.delete(it.proposal_id);
        }
      }

      if (state.data && Array.isArray(state.data.queue)) {
        updateSidebarBadge(state.data.queue.length);
      }

      if (failCount === 0) {
        ctx.toast(
          (verdict === "approve" ? "Approved " : "Rejected ") + V2.fmt.num(okCount) + (okCount === 1 ? " proposal" : " proposals"),
          { kind: "ok" }
        );
      } else {
        ctx.toast(
          (verdict === "approve" ? "Approved " : "Rejected ") + okCount + " of " + n + " (" + failCount + " failed: " + lastErr + ")",
          { kind: "error" }
        );
      }

      renderAll();
      fetchOverview(true);
    }

    /* ── Detail Drawer (Enter or row click) ──────────────────────────────── */

    function openProposalDrawer(item) {
      if (state.drawerApi) {
        state.drawerApi.close();
      }
      state.drawerProposalId = item.proposal_id;
      ctx.setParams({ id: item.proposal_id }, { replace: true });

      const isQueued = Boolean(
        state.data && Array.isArray(state.data.queue) &&
        state.data.queue.some((q) => q.proposal_id === item.proposal_id)
      );

      const noteInput = h("input", {
        type: "text",
        class: "kg-drawer-note",
        maxlength: "500",
        placeholder: "Optional decision note (recorded in gate_decisions)…",
        "aria-label": "Decision note",
      });

      const content = h("div", { class: "kg-drawer-content" });

      // Header metadata list
      const metaGrid = h("dl", { class: "kg-meta-dl" });
      const addMeta = (dt, ddNode) => {
        if (ddNode == null || ddNode === "") return;
        metaGrid.append(
          h("div", { class: "kg-meta-row" },
            h("dt", { text: dt }),
            h("dd", {}, ddNode.nodeType ? ddNode : document.createTextNode(String(ddNode)))
          )
        );
      };

      const idRow = h("span", { class: "kg-id-copy" },
        h("code", { class: "mono", text: item.proposal_id }),
        h("button", {
          type: "button",
          class: "btn ghost sm",
          onclick: () => copyText(item.proposal_id, ctx, item.proposal_id),
          text: "Copy",
        })
      );
      addMeta("Proposal ID", idRow);
      addMeta("Operation", h("span", { class: "mono", text: (item.op || "new") + " " + (item.target || "memory") + "/" + (item.kind || "fact") }));
      if (item.actor) addMeta("Actor", h("span", { class: "mono", text: item.actor }));
      addMeta("Project / scope", h("span", { class: "mono", text: (item.project || "default") + (item.scope ? " (" + item.scope + ")" : "") }));
      if (item.received_at) {
        addMeta("Received", V2.fmt.abs(item.received_at) + " (" + V2.fmt.rel(item.received_at) + ")");
      }
      if (item.why || item.decision) {
        addMeta("Gate reason", item.why || item.decision);
      }
      if (item.rule_id) {
        addMeta("Rule ID", h("code", { class: "mono", text: item.rule_id }));
      }
      if (item.corroborations != null) {
        addMeta(
          "Merged duplicates",
          item.corroborations > 0
            ? V2.fmt.num(item.corroborations) + " independent work unit(s) merged into this proposal"
            : "0 (unique submission)"
        );
      }
      if (item.mem_id) {
        addMeta("Pending memory ID", h("code", { class: "mono", text: item.mem_id }));
      }
      if (item.target_ref && item.target_ref.id) {
        const rev = item.target_ref.base_revision != null ? " (rev " + item.target_ref.base_revision + ")" : "";
        addMeta("Target reference", h("code", { class: "mono", text: item.target_ref.id + rev }));
      }
      if (item.skill_id) {
        addMeta("Skill ID", h("code", { class: "mono", text: item.skill_id + (item.change ? " (" + item.change + ")" : "") }));
      }
      if (item.source_path) {
        addMeta("Source path", h("code", { class: "mono kg-break-all", text: item.source_path }));
      }
      if (item.folder_digest) {
        addMeta("Folder SHA-256", h("code", { class: "mono kg-break-all", text: item.folder_digest }));
      }

      content.append(metaGrid);

      // S1/S2 Tags
      if (item.tags && item.tags.length) {
        const tagSec = h("div", { class: "kg-drawer-sec" },
          h("div", { class: "kg-drawer-label", text: "S1 / S2 flags" }),
          h("div", { class: "kg-tag-list" },
            item.tags.map((t) => h("span", { class: "kg-tag mono", text: t }))
          )
        );
        content.append(tagSec);
      }

      // Proposal text / snippet
      const bodyText = item.text || item.snippet || "(empty)";
      content.append(
        h("div", { class: "kg-drawer-sec" },
          h("div", { class: "kg-drawer-label", text: item.target === "skill" ? "Skill identifier / summary" : "Proposed content" }),
          h("pre", { class: "kg-drawer-pre", text: bodyText })
        )
      );

      // Skill companion files if present
      if (Array.isArray(item.companions) && item.companions.length) {
        const compList = h("ul", { class: "kg-companion-list mono" });
        for (const c of item.companions) {
          compList.append(
            h("li", {},
              h("span", { text: c.rel_path }),
              h("span", { class: "caption num", text: " (" + V2.fmt.bytes(c.bytes) + ")" })
            )
          );
        }
        content.append(
          h("div", { class: "kg-drawer-sec" },
            h("div", { class: "kg-drawer-label", text: "Companion files (" + item.companions.length + ")" }),
            compList
          )
        );
      }

      const p = provenance(item);
      const fields = h("dl", { class: "kg-meta-dl" });
      for (const key of ["kind", "actor_effective", "actor_claimed", "run_id", "project"]) {
        fields.append(h("div", { class: "kg-meta-row" }, h("dt", { text: key }), h("dd", { text: p[key] || "—" })));
      }
      content.append(h("section", { class: "kg-drawer-sec" }, h("h3", { text: "Provenance & Attestation" }),
        attestationBadge(item), fields, p.checks != null ? h("details", {}, h("summary", { text: "Checks" }),
          h("pre", { class: "kg-drawer-pre", text: JSON.stringify(p.checks, null, 2) })) : null));

      // Decision controls if item is currently waiting in the queue
      if (isQueued) {
        const actionBox = h("div", { class: "kg-drawer-actions" },
          h("label", { class: "kg-drawer-label", for: "kg-drawer-note-input", text: "Review decision" }),
          noteInput,
          h("div", { class: "kg-drawer-btns" },
            h("button", {
              type: "button",
              class: "btn primary",
              onclick: () => reviewSingle(item, "approve", noteInput.value),
              text: "Approve proposal",
            }),
            h("button", {
              type: "button",
              class: "btn danger",
              onclick: () => reviewSingle(item, "reject", noteInput.value),
              text: "Reject proposal",
            })
          )
        );
        noteInput.id = "kg-drawer-note-input";
        content.append(actionBox);
      }

      state.drawerApi = V2.ui.drawer({
        title: "Proposal " + item.proposal_id,
        content,
        onClose: () => {
          state.drawerApi = null;
          state.drawerProposalId = null;
          if (ctx.params.id) ctx.setParams({ id: null }, { replace: true });
        },
      });
    }

    /* ── 2. History & Shadow Report View ─────────────────────────────────── */

    function renderHistoryView(container) {
      const d = state.data || {};
      if (d.errors && d.errors.report && (!d.report || !Object.keys(d.report).length)) {
        V2.ui.error(container, {
          what: "Couldn't load gate history & shadow report",
          why: d.errors.report,
          onRetry: () => fetchOverview(true),
        });
        return;
      }

      const rep = d.report || {};
      const windowLabel = state.days === 1 ? "last 24 h" : "last " + state.days + " days";

      // Breakdown panels grid
      const grid = h("div", { class: "kg-report-grid" });

      grid.append(
        buildBarPanel("Decisions by rule", "Rule fire counts (" + windowLabel + ")", rep.by_rule),
        buildBarPanel("What S1 / S2 noticed", "Screening tags attached (" + windowLabel + ")", rep.tags),
        buildBarPanel("By actor & source", "Effective actor kinds and intake paths", Object.assign({}, rep.by_actor, rep.by_source)),
        buildCorroboratedPanel(rep.most_corroborated)
      );
      container.append(grid);

      // Recent screened proposals table
      const recentPanel = h("section", { class: "panel" });
      const rawRecent = rep.recent || [];
      const qLower = state.q.trim().toLowerCase();
      const filteredRecent = qLower
        ? rawRecent.filter((r) => [
            r.proposal_id, r.op, r.target, r.kind, r.project, r.state, r.snippet, r.decision,
          ].filter(Boolean).join(" ").toLowerCase().includes(qLower))
        : rawRecent;

      recentPanel.append(
        h("div", { class: "kg-panel-head" },
          h("h2", { class: "panel-title", text: "Recent gate decisions" }),
          h("span", { class: "caption num", text: V2.fmt.num(filteredRecent.length) + " shown (" + windowLabel + ")" })
        )
      );

      const tableHost = h("div");
      recentPanel.append(tableHost);
      container.append(recentPanel);

      V2.ui.table(tableHost, {
        name: "knowledge-recent",
        rows: filteredRecent,
        rowKey: (r) => r.proposal_id,
        onOpen: (r) => openProposalDrawer(r),
        emptyState: {
          title: qLower ? "No recent items match search" : "Nothing screened in this window",
          body: qLower ? "No recent gate decisions matched \"" + state.q + "\"." : "No proposals entered the gate during the " + windowLabel + ".",
          actionLabel: qLower ? "Clear search" : null,
          onAction: qLower ? () => { state.q = ""; ctx.setParams({ q: null }); renderContent(); } : null,
        },
        columns: [
          {
            key: "received_at",
            label: "When",
            width: "120px",
            render: (r) => h("span", { class: "num", title: V2.fmt.abs(r.received_at), text: V2.fmt.rel(r.received_at) }),
          },
          {
            key: "proposal_id",
            label: "ID",
            mono: true,
            width: "160px",
            render: (r) => r.proposal_id,
          },
          {
            key: "kind",
            label: "What",
            mono: true,
            width: "140px",
            render: (r) => (r.op || "new") + " " + (r.target || "memory") + "/" + (r.kind || "fact"),
          },
          {
            key: "project",
            label: "Project",
            mono: true,
            width: "120px",
            render: (r) => r.project || "default",
          },
          {
            key: "snippet",
            label: "Text",
            render: (r) => h("span", { title: r.snippet || "", text: r.snippet || "—" }),
          },
          {
            key: "decision",
            label: "Decision / state",
            width: "240px",
            render: (r) => renderDecisionCell(r),
          },
        ],
        rowActions: [
          {
            label: "Details",
            onRun: (r) => openProposalDrawer(r),
          },
        ],
      });
    }

    function renderDecisionCell(r) {
      const dec = r.decision || r.state || "undecided";
      let st = "idle";
      if (dec.includes("approve")) st = "ok";
      else if (dec.includes("reject")) st = "error";
      else if (dec.includes("queue") || dec.includes("awaiting") || dec.includes("evidence")) st = "warn";
      return V2.ui.status(st, dec);
    }

    function buildBarPanel(title, subtitle, obj) {
      const panel = h("section", { class: "panel kg-subpanel" },
        h("h2", { class: "panel-title", text: title }),
        h("p", { class: "caption kg-subpanel-sub", text: subtitle })
      );
      const entries = Object.entries(obj || {}).sort((a, b) => b[1] - a[1]);
      if (!entries.length) {
        panel.append(h("div", { class: "secondary kg-mini-empty", text: "Nothing recorded in this window." }));
        return panel;
      }
      const max = entries[0][1] || 1;
      const list = h("div", { class: "kg-bars" });
      for (const [k, v] of entries) {
        const info = ACTION_LABELS[k];
        const pct = Math.max(3, Math.round((v / max) * 100));
        list.append(
          h("div", { class: "kg-bar-row" },
            h("span", { class: "kg-bar-key mono", title: k, text: info ? info.label + " (" + k + ")" : k }),
            h("span", { class: "kg-bar-track", "aria-hidden": "true" },
              h("span", { class: "kg-bar-fill", style: "width:" + pct + "%" })
            ),
            h("span", { class: "kg-bar-val num", text: V2.fmt.num(v) })
          )
        );
      }
      panel.append(list);
      return panel;
    }

    function buildCorroboratedPanel(corroboratedObj) {
      const panel = h("section", { class: "panel kg-subpanel" },
        h("h2", { class: "panel-title", text: "Merged-into corroborations" }),
        h("p", { class: "caption kg-subpanel-sub", text: "Proposals corroborated by independent work units" })
      );
      const entries = Object.entries(corroboratedObj || {}).sort((a, b) => b[1] - a[1]);
      if (!entries.length) {
        panel.append(h("div", { class: "secondary kg-mini-empty", text: "No duplicate proposals merged into a waiting item in this window." }));
        return panel;
      }
      const list = h("div", { class: "kg-bars" });
      for (const [pid, count] of entries) {
        list.append(
          h("div", { class: "kg-bar-row" },
            h("code", { class: "kg-bar-key mono", text: pid }),
            h("span", { class: "secondary", text: "merged copies" }),
            h("span", { class: "kg-bar-val num", text: "+" + V2.fmt.num(count) })
          )
        );
      }
      panel.append(list);
      return panel;
    }

    /* ── 3. Rules in Force View ──────────────────────────────────────────── */

    function renderRulesView(container) {
      const d = state.data || {};
      if (d.errors && d.errors.rules && (!d.rules || !d.rules.version)) {
        V2.ui.error(container, {
          what: "Couldn't load active ruleset",
          why: d.errors.rules,
          onRetry: () => fetchOverview(true),
        });
        return;
      }

      const rs = d.rules || {};
      const panel = h("section", { class: "panel" });

      const head = h("div", { class: "kg-panel-head" },
        h("div", {},
          h("h2", { class: "panel-title", text: "Active gate ruleset" }),
          h("p", { class: "secondary", text: "Edit services/worker-memory/app/gate/default_rules.yaml; test changes first with POST /v1/knowledge/rules/dry-run. A broken file keeps the last valid version in force." })
        ),
        rs.yaml
          ? h("button", {
              type: "button",
              class: "btn sm",
              onclick: () => copyText(rs.yaml, ctx, "rules YAML"),
              text: "Copy YAML",
            })
          : null
      );
      panel.append(head);

      if (rs.file_error) {
        panel.append(
          h("div", { class: "kg-alert", role: "alert" },
            V2.ui.status("error", "Rules file error"),
            h("span", { text: rs.file_error })
          )
        );
      }

      const metaStrip = h("dl", { class: "kg-rules-meta" },
        h("div", {},
          h("dt", { class: "caption", text: "Version" }),
          h("dd", { class: "num", text: rs.version != null ? "v" + rs.version : "—" })
        ),
        h("div", {},
          h("dt", { class: "caption", text: "SHA-256" }),
          h("dd", { class: "mono", title: rs.sha256 || "", text: rs.sha256 ? rs.sha256.slice(0, 16) + "…" : "—" })
        ),
        h("div", {},
          h("dt", { class: "caption", text: "Activated" }),
          h("dd", { class: "num", title: V2.fmt.abs(rs.created_at), text: rs.created_at ? V2.fmt.rel(rs.created_at) : "—" })
        ),
        h("div", {},
          h("dt", { class: "caption", text: "Source path" }),
          h("dd", { class: "mono kg-break-all", text: rs.source || "—" })
        )
      );
      panel.append(metaStrip);

      const qLower = state.q.trim().toLowerCase();
      let yamlText = rs.yaml || "";
      if (qLower && yamlText) {
        const matchingLines = yamlText
          .split("\n")
          .map((line, i) => ({ line, no: i + 1 }))
          .filter((item) => item.line.toLowerCase().includes(qLower));
        yamlText = matchingLines.length
          ? matchingLines.map((item) => String(item.no).padStart(4, " ") + ": " + item.line).join("\n")
          : "# No lines in rules YAML matched \"" + state.q + "\"";
      }

      panel.append(h("pre", { class: "kg-yaml-box mono", text: yamlText || "(no YAML returned)" }));
      container.append(panel);
    }
  },
});

/* ── pure parsing / sorting helpers ────────────────────────────────────────── */

function parseDays(raw) {
  const n = Number(raw);
  if (n === 1 || n === 7 || n === 30) return n;
  return 7;
}

function parseView(raw) {
  if (raw === "history" || raw === "rules" || raw === "queue") return raw;
  return "queue";
}

function parseSort(raw) {
  if (!raw || typeof raw !== "string") return { key: "received_at", dir: "desc" };
  const [key, dir] = raw.split(":");
  const validKeys = ["received_at", "text", "actor", "project", "kind"];
  return {
    key: validKeys.includes(key) ? key : "received_at",
    dir: dir === "asc" ? "asc" : "desc",
  };
}

function sortQueue(rows, sort) {
  const dir = sort.dir === "asc" ? 1 : -1;
  return rows.slice().sort((a, b) => {
    if (sort.key === "received_at") {
      return ((a.received_at || 0) - (b.received_at || 0)) * dir;
    }
    const va = String(a[sort.key] || "").toLowerCase();
    const vb = String(b[sort.key] || "").toLowerCase();
    if (va < vb) return -1 * dir;
    if (va > vb) return 1 * dir;
    return ((b.received_at || 0) - (a.received_at || 0));
  });
}

})();

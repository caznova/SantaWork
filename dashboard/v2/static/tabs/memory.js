/* Tab type: admin-info + action — inspect and deliberately maintain worker memory.
   This module uses only the V2 API. The legacy dashboard has extra presentation tabs, but the
   backend has no bulk-delete endpoint, so this view intentionally keeps destructive actions per memory. */
(function () {
"use strict";

const API = "/api/svc/memory/";
const PAGE_SIZE = 25;
const KINDS = ["fact", "preference", "decision"];
const STATUSES = ["approved", "pending", "unpublished", "all"];
let cleanup = [];
let requestVersion = 0;

function make(tag, attrs) {
  const node = document.createElement(tag);
  const a = attrs || {};
  Object.keys(a).forEach((key) => {
    const value = a[key];
    if (value == null) return;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key === "value") node.value = value;
    else if (key === "checked") node.checked = Boolean(value);
    else if (key === "disabled") node.disabled = Boolean(value);
    else if (key.slice(0, 2) === "on") node.addEventListener(key.slice(2).toLowerCase(), value);
    else node.setAttribute(key, value);
  });
  for (let i = 2; i < arguments.length; i += 1) {
    const child = arguments[i];
    if (child != null) node.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return node;
}

function button(label, className, handler) {
  return make("button", { type: "button", class: className || "btn", text: label, onclick: handler });
}

function primaryAction(form, label, action) {
  const primary = button(label, "btn primary", action);
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    if (!primary.disabled) action();
  });
  return primary;
}

function memoryStatus(row) {
  if (row.status === "pending") return "pending";
  if (row.unpublished || row.indexed === false || row.published === false) return "unpublished";
  return row.status || "approved";
}

function statusNode(row) {
  const status = memoryStatus(row);
  if (status === "approved") return V2.ui.status("ok", "approved");
  if (status === "pending") return V2.ui.status("warn", "pending");
  if (status === "unpublished") return V2.ui.status("warn", "unpublished");
  return V2.ui.status("idle", status);
}

function timeNode(row, field, fallback) {
  const value = row[field] || (fallback ? row[fallback] : null);
  if (!value) return make("span", { class: "memory-muted", text: "—" });
  const title = fallback && !row[field]
    ? "Source omitted " + field + "; showing " + fallback
    : V2.fmt.abs(value);
  return make("time", { class: "memory-time", title, text: V2.fmt.rel(value) });
}

function lastUsed(row) {
  return row.last_used_at || row.last_used || row.last_accessed_at || row.used_at || null;
}

function excerpt(row) {
  const text = String(row.text || "");
  const value = text.length > 160 ? text.slice(0, 160) + "…" : text || "—";
  return make("span", { class: "memory-excerpt", title: text, text: value });
}

function scopeLabel(row) {
  const scope = row.scope || (row.project ? "project" : "shared");
  const project = row.project || "shared";
  return make("span", { class: "memory-scope" },
    make("span", { class: "memory-scope-name", text: project }),
    make("span", { class: "memory-muted", text: scope === "shared" ? "shared" : "project" }));
}

function kindNode(row) {
  return make("span", { class: "memory-kind", text: row.kind || "fact" });
}

function activeFilters(state) {
  const filters = [];
  if (state.q) filters.push({ key: "q", label: "Search: " + state.q });
  if (state.project !== "all") filters.push({ key: "project", label: "Project: " + state.project });
  if (state.kind !== "all") filters.push({ key: "kind", label: "Kind: " + state.kind });
  if (state.status !== "approved") filters.push({ key: "status", label: "Status: " + state.status });
  if (state.mode === "semantic") filters.push({ key: "mode", label: "Search: semantic" });
  return filters;
}

function namesForExport(overview) {
  const listed = (overview && overview.projects) || [];
  const projects = new Set(listed.filter((name) => name && name !== "shared"));
  return Array.from(projects).sort();
}

function resultMessage(result, verb) {
  const body = result && (result.result || result);
  if (body && body.published === false) return verb + " — index publication is still outstanding";
  if (body && body.fully_purged === false) return verb + " — authority deletion completed; vector purge is still outstanding";
  return verb;
}

function downloadExport(result, scope, project) {
  const suffix = scope === "shared" ? "shared" : project;
  const content = JSON.stringify({
    scope: result.scope,
    project: result.project,
    count: result.count,
    results: result.results,
  }, null, 2);
  const blob = new Blob([content], { type: "application/json" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = "memories_" + suffix + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 0);
}

V2.register({
  id: "memory",
  title: "Memory",
  group: "Knowledge",
  keys: "m",
  purpose: "Inspect what workers remember and deliberately keep, revise, or forget it.",

  mount(host, ctx) {
    const state = {
      q: ctx.params.q || "",
      project: ctx.params.project || "all",
      kind: KINDS.includes(ctx.params.kind) ? ctx.params.kind : "all",
      status: STATUSES.includes(ctx.params.status) ? ctx.params.status : "approved",
      mode: ctx.params.mode === "semantic" ? "semantic" : "keyword",
      page: Math.max(1, Number(ctx.params.page) || 1),
      rows: [],
      total: 0,
      overview: null,
      loaded: false,
      lastError: null,
    };
    const root = make("div", { class: "t-memory" });
    host.append(root);

    const addButton = button("Add memory", "btn primary", () => openCreate());
    const exportButton = button("Export", "btn", () => openExport());
    const reorg = button("Reorganize Memory", "btn", reorganize);
    ctx.actions.append(addButton, exportButton, reorg,
      make("a", { class: "btn ghost", href: "#/settings", text: "Watcher & Reorg Settings" }));

    async function reorganize() {
      async function run(apply) {
        reorg.textContent = apply ? "Reorganizing…" : "Previewing…";
        const { result } = await V2.api.post(API + "reorganize", { apply });
        if (result.status === "busy") throw new Error("Memory reorganization is already running.");
        if (result.error) throw new Error(result.error);
        return result;
      }
      reorg.disabled = true;
      try {
        const { rows, counts, deferred } = await run(false);
        if (!mounted) return;
        const summary = `${rows} memories across all scopes: ${counts.merge} to merge, ${counts.delete} to archive, ${counts.quarantine} to quarantine; ${deferred} deferred.`;
        if (counts.merge + counts.delete + counts.quarantine <= deferred) {
          ctx.toast("Dry-Run Preview: " + summary, { kind: "info" });
          return;
        }
        const confirmed = await ctx.confirm({
          title: "Dry-Run Preview",
          body: summary + " Apply recalculates the plan and saves a snapshot first.",
          confirmLabel: "Apply Reorganize", cancelLabel: "Cancel", danger: true,
        });
        if (!confirmed || !mounted) return;
        const { applied, conflicts } = await run(true);
        if (!mounted) return;
        ctx.toast(`Memory reorganized: ${applied} applied, ${conflicts} conflicts.`, { kind: conflicts ? "warn" : "ok" });
        await load(true);
      } catch (error) {
        if (mounted) ctx.toast(error.message, { kind: "error" });
      } finally {
        reorg.disabled = false;
        reorg.textContent = "Reorganize Memory";
      }
    }

    const pageSearch = document.getElementById("page-search");
    let searchTimer = null;
    const onSearchInput = () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        const next = pageSearch.value.trim();
        if (next === state.q) return;
        state.q = next;
        state.page = 1;
        setParams({ q: next, page: "" }, true);
        load(false);
      }, 300);
    };
    pageSearch.addEventListener("input", onSearchInput);
    cleanup.push(() => {
      clearTimeout(searchTimer);
      pageSearch.removeEventListener("input", onSearchInput);
    });

    function setParams(patch, replace) {
      ctx.setParams(patch, { replace: Boolean(replace) });
    }

    function setStateFromParams() {
      state.q = ctx.params.q || "";
      state.project = ctx.params.project || "all";
      state.kind = KINDS.includes(ctx.params.kind) ? ctx.params.kind : "all";
      state.status = STATUSES.includes(ctx.params.status) ? ctx.params.status : "approved";
      state.mode = ctx.params.mode === "semantic" ? "semantic" : "keyword";
      state.page = Math.max(1, Number(ctx.params.page) || 1);
    }

    function updateFilters(patch) {
      Object.assign(state, patch);
      if ("project" in patch || "kind" in patch || "status" in patch || "mode" in patch) state.page = 1;
      setParams({
        project: state.project === "all" ? "" : state.project,
        kind: state.kind === "all" ? "" : state.kind,
        status: state.status === "approved" ? "" : state.status,
        mode: state.mode === "keyword" ? "" : state.mode,
        page: state.page === 1 ? "" : state.page,
      });
      load(false);
    }

    function clearFilters() {
      state.q = "";
      state.project = "all";
      state.kind = "all";
      state.status = "approved";
      state.mode = "keyword";
      state.page = 1;
      pageSearch.value = "";
      setParams({ q: "", project: "", kind: "", status: "", mode: "", page: "" });
      load(false);
    }

    function filterCount(type, value) {
      const overview = state.overview;
      if (!overview) return null;
      if (type === "project") return (overview.project_breakdown || {})[value] || 0;
      if (type === "kind") return (overview.kind_breakdown || {})[value] || 0;
      const summary = overview.summary || {};
      if (value === "approved") return summary.active_memories || 0;
      if (value === "pending") return summary.pending_proposals || 0;
      if (value === "unpublished") return summary.approved_unindexed || 0;
      if (value === "all") return (summary.active_memories || 0) + (summary.pending_proposals || 0) + (summary.approved_unindexed || 0);
      return null;
    }

    function facetButton(label, current, type, entries) {
      const selected = entries.find((entry) => entry.value === current);
      const count = selected ? filterCount(type, selected.value) : null;
      const labelText = label + ": " + (selected ? selected.label : current) + (count == null ? "" : " (" + V2.fmt.num(count) + ")");
      const trigger = button(labelText + " ▾", "btn", () => {
        const items = entries.map((entry) => {
          const n = filterCount(type, entry.value);
          return {
            label: entry.label + (n == null ? "" : " (" + V2.fmt.num(n) + ")"),
            checked: entry.value === current,
            onSelect() { updateFilters({ [type]: entry.value }); },
          };
        });
        V2.ui.menu(trigger, items);
      });
      return trigger;
    }

    function render() {
      root.textContent = "";
      if (!state.loaded) {
        V2.ui.error(root, {
          what: "Couldn't reach worker-memory",
          why: state.lastError ? state.lastError.message : "The service did not return a memory list.",
          onRetry: () => load(true),
        });
        return;
      }

      const toolbar = make("section", { class: "memory-toolbar", "aria-label": "Memory filters" });
      const summary = make("div", { class: "memory-summary" });
      summary.append(make("strong", { text: V2.fmt.num(state.total) + " memories" }));
      summary.append(make("span", { class: "memory-muted", text: state.mode === "semantic" ? "semantic results" : "matching the current filters" }));
      const gw = state.overview && state.overview.gateway;
      if (gw && gw.role_label) {
        summary.append(V2.ui.status(gw.healthy === false ? "error" : "ok", gw.role_label));
      }
      toolbar.append(summary);

      const facets = make("div", { class: "memory-facets" });
      const projects = ["all", "shared"].concat(namesForExport(state.overview));
      const uniqueProjects = Array.from(new Set(projects));
      if (!uniqueProjects.includes(state.project)) uniqueProjects.push(state.project);
      facets.append(
        facetButton("Project", state.project, "project", uniqueProjects.map((value) => ({ value, label: value }))),
        facetButton("Kind", state.kind, "kind", ["all"].concat(KINDS).map((value) => ({ value, label: value }))),
        facetButton("Status", state.status, "status", STATUSES.map((value) => ({ value, label: value })))
      );
      const mode = make("div", { class: "memory-mode", role: "group", "aria-label": "Search mode" });
      [
        ["keyword", "Keyword"],
        ["semantic", "Semantic"],
      ].forEach(([value, label]) => {
        const modeButton = button(label, "btn" + (state.mode === value ? " primary" : ""), () => {
          if (value === "semantic" && !state.q) {
            ctx.toast("Enter a search query before using semantic search.", { kind: "info" });
            pageSearch.focus();
            return;
          }
          updateFilters({ mode: value });
        });
        mode.append(modeButton);
      });
      facets.append(mode);
      toolbar.append(facets);
      root.append(toolbar);

      const chips = make("div", { class: "v2-chips" });
      V2.ui.chips(chips, activeFilters(state), (key) => {
        if (key === "q") {
          state.q = "";
          pageSearch.value = "";
          state.page = 1;
          setParams({ q: "", page: "" });
          load(false);
        } else if (key === "project") updateFilters({ project: "all" });
        else if (key === "kind") updateFilters({ kind: "all" });
        else if (key === "status") updateFilters({ status: "approved" });
        else if (key === "mode") updateFilters({ mode: "keyword" });
      }, activeFilters(state).length ? clearFilters : null);
      root.append(chips);

      if (state.lastError) {
        const notice = make("div", { class: "memory-service-notice", role: "status" },
          V2.ui.status("warn", "worker-memory unavailable"),
          make("span", { text: state.lastError.message }),
          button("Retry", "btn sm", () => load(true)));
        root.append(notice);
      }

      const tableHost = make("div", { class: "memory-table" });
      root.append(tableHost);
      const hasFilters = activeFilters(state).length || state.q;
      V2.ui.table(tableHost, {
        name: "memory",
        rows: state.rows,
        rowKey: (row) => row.mem_id,
        density: "regular",
        columns: [
          { key: "text", label: "Memory", width: "40%", render: excerpt },
          { key: "project", label: "Project / scope", width: "16%", render: scopeLabel },
          { key: "kind", label: "Kind", width: "10%", render: kindNode },
          { key: "status", label: "Status", width: "14%", render: statusNode },
          { key: "created_at", label: "Created", width: "10%", render: (row) => timeNode(row, "created_at", "updated_at") },
          { key: "last_used_at", label: "Last used", width: "10%", render: (row) => {
            const value = lastUsed(row);
            return value ? make("time", { class: "memory-time", title: V2.fmt.abs(value), text: V2.fmt.rel(value) }) : make("span", { class: "memory-muted", text: "—" });
          } },
        ],
        onOpen: openDetail,
        emptyState: hasFilters ? {
          title: "No memories match these filters",
          body: "Try changing the project, kind, status, or search query.",
          actionLabel: "Clear filters",
          onAction: clearFilters,
        } : {
          title: "No memories yet",
          body: "Approved worker memories will appear here after a worker proposes and an admin publishes them.",
          actionLabel: "Add memory",
          onAction: openCreate,
        },
      });
      tableHost.querySelectorAll("tbody tr").forEach((rowElement) => {
        rowElement.addEventListener("click", (event) => {
          if (event.target.closest("button, input, a")) return;
          const key = rowElement.dataset.key;
          const row = state.rows.find((item) => item.mem_id === key);
          if (row) openDetail(row);
        });
      });

      if (state.mode !== "semantic" && state.total > PAGE_SIZE) {
        const maxPage = Math.max(1, Math.ceil(state.total / PAGE_SIZE));
        const pager = make("nav", { class: "memory-pager", "aria-label": "Memory pages" });
        const previous = button("Previous", "btn", () => {
          if (state.page > 1) {
            state.page -= 1;
            setParams({ page: state.page === 1 ? "" : state.page });
            load(false);
          }
        });
        previous.disabled = state.page <= 1;
        const next = button("Next", "btn", () => {
          if (state.page < maxPage) {
            state.page += 1;
            setParams({ page: state.page });
            load(false);
          }
        });
        next.disabled = state.page >= maxPage;
        pager.append(make("span", { class: "memory-muted", text: "Page " + state.page + " of " + maxPage }), previous, next);
        root.append(pager);
      }
    }

    let skeleton = null;
    let mounted = true;
    cleanup.push(() => { mounted = false; skeleton?.cancel(); });
    async function load(force) {
      if (!mounted) return;
      const version = ++requestVersion;
      if (!state.loaded && !skeleton) skeleton = V2.ui.skeleton(root, 8, "table");
      const sk = skeleton;
      try {
        await loadList(force, version);
      } finally {
        if (sk && version === requestVersion) {
          sk.cancel();
          skeleton = null;
        }
      }
    }

    async function loadList(force, version) {
      const overviewRequest = V2.api.get(API + "overview", force ? { refresh: 1 } : null);
      let memoriesRequest;
      if (state.mode === "semantic" && !state.q) {
        memoriesRequest = Promise.resolve({ results: [], total: 0 });
      } else if (state.mode === "semantic") {
        memoriesRequest = V2.api.post(API + "search", { query: state.q, project: state.project, limit: 50 });
      } else {
        memoriesRequest = V2.api.get(API + "memories", {
          project: state.project,
          kind: state.kind,
          status: state.status,
          search: state.q || undefined,
          limit: PAGE_SIZE,
          offset: (state.page - 1) * PAGE_SIZE,
          refresh: force ? 1 : undefined,
        });
      }
      const [overviewResult, memoriesResult] = await Promise.allSettled([overviewRequest, memoriesRequest]);
      if (version !== requestVersion) return;
      if (memoriesResult.status === "rejected") {
        state.lastError = memoriesResult.reason;
        render();
        throw memoriesResult.reason;
      }
      const data = memoriesResult.value || {};
      let rows = data.results || [];
      if (state.mode === "semantic") {
        rows = rows.filter((row) => (state.kind === "all" || row.kind === state.kind)
          && (state.status === "all" || memoryStatus(row) === state.status));
      }
      state.rows = rows;
      state.total = state.mode === "semantic" ? rows.length : (data.total == null ? rows.length : data.total);
      if (overviewResult.status === "fulfilled") {
        state.overview = overviewResult.value;
        state.lastError = null;
      } else {
        state.lastError = overviewResult.reason;
      }
      state.loaded = true;
      ctx.setFreshness(Date.now() / 1000, { stale: false });
      render();
    }

    async function runAction(sub, body, labels, after) {
      const confirmed = await ctx.confirm({
        title: labels.title,
        body: labels.body,
        confirmLabel: labels.confirmLabel,
        cancelLabel: labels.cancelLabel || "Keep",
        danger: Boolean(labels.danger),
      });
      if (!confirmed || !mounted) return null;
      try {
        const result = await V2.api.post(API + sub, body);
        if (!mounted) return result;
        ctx.toast(resultMessage(result, labels.done), { kind: "ok" });
        if (after) after(result);
        load(true).catch(() => {});
        return result;
      } catch (error) {
        if (mounted) ctx.toast(error.message, { kind: "error" });
        return null;
      }
    }

    function addMetadata(content, key, value, mono) {
      if (value == null || value === "") return;
      const row = make("div", { class: "memory-meta-row" });
      row.append(make("dt", { text: key }));
      row.append(make("dd", { class: mono ? "mono" : "", text: Array.isArray(value) ? value.join(", ") : String(value) }));
      content.append(row);
    }

    function openDetail(row) {
      const content = make("div", { class: "memory-detail" });
      const top = make("div", { class: "memory-detail-status" });
      top.append(statusNode(row), kindNode(row), scopeLabel(row));
      content.append(top);
      content.append(make("pre", { class: "memory-full-text", text: row.text || "—" }));
      const metadata = make("dl", { class: "memory-metadata" });
      [
        ["Memory ID", row.mem_id, true],
        ["Revision", row.revision, true],
        ["Lineage", row.lineage_id, true],
        ["Created", row.created_at ? V2.fmt.abs(row.created_at) : "—", false],
        ["Updated", row.updated_at ? V2.fmt.abs(row.updated_at) : "—", false],
        ["Last used", lastUsed(row) ? V2.fmt.abs(lastUsed(row)) : "Not supplied by worker-memory", false],
        ["Source", [row.source_role, row.source_host].filter(Boolean).join(" @ "), false],
        ["Approved by", row.approved_by, false],
        ["Score", row.score == null ? null : Number(row.score).toFixed(3), true],
      ].forEach(([key, value, mono]) => addMetadata(metadata, key, value, mono));
      content.append(metadata);

      const actions = make("div", { class: "memory-detail-actions" });
      const copy = button("Copy text", "btn", () => copyText(row.text || ""));
      actions.append(copy);
      const status = memoryStatus(row);
      if (status === "pending") {
        actions.append(button("Approve", "btn primary", () => approve(row, drawer)));
        actions.append(button("Reject", "btn danger", () => reject(row, drawer)));
      } else {
        if (row.revision != null) actions.append(button("Edit", "btn", () => edit(row, drawer)));
        actions.append(button("Forget", "btn danger", () => forget(row, drawer)));
      }
      content.append(actions);
      const drawer = V2.ui.drawer({ title: "Memory detail", content });
    }

    function copyText(value) {
      if (!navigator.clipboard || !navigator.clipboard.writeText) {
        ctx.toast("Clipboard access is unavailable in this browser.", { kind: "error" });
        return;
      }
      navigator.clipboard.writeText(value).then(
        () => ctx.toast("Memory text copied.", { kind: "ok" }),
        () => ctx.toast("Couldn't copy memory text.", { kind: "error" })
      );
    }

    function approve(row, drawer) {
      const body = { mem_id: row.mem_id };
      if (row.revision != null) body.expected_revision = row.revision;
      runAction("approve", body, {
        title: "Approve memory",
        body: "Publish this pending memory so workers can recall it.",
        confirmLabel: "Approve and publish",
        done: "Memory approved and published",
      }, () => drawer.close());
    }

    function reject(row, drawer) {
      runAction("reject", { mem_id: row.mem_id }, {
        title: "Reject memory",
        body: "This proposal will not be published to worker memory.",
        confirmLabel: "Reject memory",
        done: "Memory proposal rejected",
        danger: true,
      }, () => drawer.close());
    }

    function forget(row, drawer) {
      runAction("delete", { mem_id: row.mem_id }, {
        title: "Forget 1 memory",
        body: "Forget this memory from the authority store and vector index. This cannot be undone from the dashboard.",
        confirmLabel: "Forget 1 memory",
        cancelLabel: "Keep",
        done: "Memory forgotten",
        danger: true,
      }, () => drawer.close());
    }

    function edit(row, previousDrawer) {
      previousDrawer.close();
      const form = make("form", { class: "memory-form" });
      const text = make("textarea", { rows: "8", value: row.text || "", "aria-label": "Memory text" });
      const note = make("p", { class: "memory-muted", text: "Saving creates a new revision and supersedes the current one." });
      const actions = make("div", { class: "memory-form-actions" });
      const drawer = V2.ui.drawer({ title: "Edit memory", content: form });
      const save = primaryAction(form, "Save revision", async () => {
        const nextText = text.value.trim();
        if (!nextText) {
          ctx.toast("Memory text is required.", { kind: "error" });
          text.focus();
          return;
        }
        if (nextText === String(row.text || "")) {
          ctx.toast("There are no changes to save.", { kind: "info" });
          return;
        }
        const result = await runAction("update", {
          mem_id: row.mem_id,
          text: nextText,
          expected_revision: row.revision || 1,
        }, {
          title: "Save new memory revision",
          body: "Replace the current text with this revised memory.",
          confirmLabel: "Save revision",
          done: "Memory revision saved",
        }, () => drawer.close());
        return result;
      });
      actions.append(button("Cancel", "btn", () => drawer.close()), save);
      form.append(make("label", { text: "Memory text" }), text, note, actions);
      setTimeout(() => text.focus(), 0);
    }

    function openCreate() {
      const form = make("form", { class: "memory-form" });
      const scope = make("select", { "aria-label": "Memory scope" });
      scope.append(make("option", { value: "project", text: "Project" }), make("option", { value: "shared", text: "Shared" }));
      const project = make("input", { type: "text", value: state.project !== "all" && state.project !== "shared" ? state.project : "default", "aria-label": "Project" });
      const kind = make("select", { "aria-label": "Memory kind" });
      KINDS.forEach((value) => kind.append(make("option", { value, text: value })));
      const text = make("textarea", { rows: "8", "aria-label": "Memory text", placeholder: "Write one atomic fact, preference, or human decision (human input/response only, never coding work)." });
      const autoApprove = make("input", { type: "checkbox", checked: "checked" });
      const scopeField = make("label", { text: "Scope" }, scope);
      const projectField = make("label", { text: "Project" }, project);
      const kindField = make("label", { text: "Kind" }, kind);
      const fields = make("div", { class: "memory-form-grid" }, scopeField, projectField, kindField);
      const approval = make("label", { class: "memory-checkbox" }, autoApprove, "Approve and publish immediately");
      const actions = make("div", { class: "memory-form-actions" });
      const drawer = V2.ui.drawer({ title: "Add memory", content: form });
      const syncScope = () => { projectField.hidden = scope.value === "shared"; };
      scope.addEventListener("change", syncScope);
      syncScope();
      const save = primaryAction(form, "Create memory", async () => {
        const content = text.value.trim();
        const projectValue = project.value.trim();
        if (!content) {
          ctx.toast("Memory text is required.", { kind: "error" });
          text.focus();
          return;
        }
        if (scope.value === "project" && !projectValue) {
          ctx.toast("A project is required for project-scoped memory.", { kind: "error" });
          project.focus();
          return;
        }
        const body = { scope: scope.value, kind: kind.value, text: content, auto_approve: autoApprove.checked };
        if (scope.value === "project") body.project = projectValue;
        const result = await runAction("create", body, {
          title: "Create memory",
          body: "Save this " + kind.value + " in " + (scope.value === "shared" ? "shared scope" : "project " + projectValue) + ".",
          confirmLabel: autoApprove.checked ? "Create and publish" : "Create proposal",
          cancelLabel: "Keep editing",
          done: autoApprove.checked ? "Memory created" : "Memory proposal created",
        }, () => drawer.close());
        return result;
      });
      actions.append(button("Cancel", "btn", () => drawer.close()), save);
      form.append(fields, make("label", { text: "Memory text" }), text, approval, actions);
      setTimeout(() => text.focus(), 0);
    }

    function openExport() {
      const form = make("form", { class: "memory-form" });
      const scope = make("select", { "aria-label": "Export scope" });
      scope.append(make("option", { value: "shared", text: "Shared scope" }));
      namesForExport(state.overview).forEach((project) => {
        scope.append(make("option", { value: "project:" + project, text: "Project: " + project }));
      });
      if (state.project !== "all" && state.project !== "shared") scope.value = "project:" + state.project;
      const note = make("p", { class: "memory-muted", text: "Exports approved, indexed records as JSON. The browser downloads the result locally." });
      const actions = make("div", { class: "memory-form-actions" });
      const drawer = V2.ui.drawer({ title: "Export memory", content: form });
      const run = primaryAction(form, "Download JSON", async () => {
        const selected = scope.value;
        const [scopeValue, project] = selected.split(":");
        run.disabled = true;
        try {
          const result = await V2.api.get(API + "export", scopeValue === "shared" ? { scope: "shared" } : { scope: "project", project });
          downloadExport(result, scopeValue, project || "shared");
          ctx.toast(V2.fmt.num(result.count || 0) + " memories exported.", { kind: "ok" });
          drawer.close();
        } catch (error) {
          ctx.toast(error.message, { kind: "error" });
        } finally {
          run.disabled = false;
        }
      });
      actions.append(button("Cancel", "btn", () => drawer.close()), run);
      form.append(make("label", { text: "Scope / project" }, scope), note, actions);
    }

    const onHashChange = () => {
      setStateFromParams();
      load(false).catch(() => {});
    };
    window.addEventListener("hashchange", onHashChange);
    cleanup.push(() => window.removeEventListener("hashchange", onHashChange));

    ctx.poll(() => load(false), 30000);
  },

  unmount() {
    requestVersion += 1;
    cleanup.forEach((fn) => fn());
    cleanup = [];
  },

  navMeta(shared) {
    return Promise.resolve(shared ? shared.status : V2.api.get("/api/status")).then((status) => {
      const raw = status && status.services && (status.services.worker_memory || status.services["worker-memory"]);
      const service = typeof raw === "string" ? { status: raw, latency_ms: null } : raw;
      if (!service || service.status === "unknown") return { state: "idle", text: "probing" };
      if (service.status === "online" || service.status === "ok") {
        const prefix = service.storage_role === "host" ? "Host · "
                     : service.storage_role === "client" ? "Client · "
                     : service.storage_role === "local" ? "Local · " : "";
        const lat = service.latency_ms == null ? (prefix ? prefix.slice(0, -3) : "online") : (prefix + service.latency_ms + " ms");
        return { state: "ok", text: lat };
      }
      return { state: "error", text: service.storage_role === "client" ? "host offline" : "offline" };
    }).catch(() => ({ state: "error", text: "offline" }));
  },
});

})();

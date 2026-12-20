/* Tab type: operational — answers "what is running, what is stuck, what needs my decision right now?" (DESIGN.md §1). */
(function () {
"use strict";

const POLL_MS = 5000;
const STUCK_AFTER_S = 20 * 60;
// Finished work (done / failed / idle agents) stays visible this long, then the row is replaced
// by a "N finished hidden" note so the tree only shows what is current.
const FINISHED_HIDE_S = 10 * 60;
const WAITING_ON_MAX = 3; // ids named inline before "+N more" (the full list stays in the title)

const TREE_PROJ_KEY = "santa.v2.overview.collapsedProjects";
const TREE_PIPE_KEY = "santa.v2.overview.collapsedPipelines";

const serviceLabels = {
  code_index: "Code index",
  skill_resolver: "Skill resolver",
  worker_memory: "Worker memory",
};
let latestSnapshot = null;
let previousCounts = null;
let currentRoot = null;
let loadSequence = 0;
let currentTreeRoot = null; // .ov-tree-root of the "Running now" panel
let lastTree = null;
let focusedRowKey = null; // tree row to re-focus after the 5 s re-render

function loadSet(key) {
  try {
    const raw = localStorage.getItem(key);
    return new Set(raw ? JSON.parse(raw) : []);
  } catch {
    return new Set();
  }
}

function saveSet(key, set) {
  try {
    localStorage.setItem(key, JSON.stringify(Array.from(set)));
  } catch { /* ignore */ }
}

function normalizeService(service) {
  if (!service) return null;
  if (typeof service === "string") return { status: service, latency_ms: null };
  return service;
}

function stateForService(rawService) {
  const service = normalizeService(rawService);
  if (!service || service.status === "unknown") return "idle";
  return service.status === "online" ? "ok" : "error";
}

function roleTagForService(rawService) {
  const service = normalizeService(rawService);
  if (!service) return "";
  if (service.role_label) return service.role_label;
  if (service.storage_role === "host") return "Storage Host · Central store";
  if (service.storage_role === "client") {
    return "Client · Uses " + (service.host_name || "Master");
  }
  if (service.storage_role === "local") return "Local Storage · Stored on this machine";
  return "";
}

function labelForService(rawService) {
  const service = normalizeService(rawService);
  if (!service || service.status === "unknown") return "Checking";
  const roleTag = roleTagForService(service);
  if (service.status === "online") {
    return roleTag ? ("Online · " + roleTag) : "Online";
  }
  return roleTag ? ("Offline · " + roleTag) : "Offline";
}

function worstState(items) {
  if (items.some((item) => item.state === "error")) return "error";
  if (items.some((item) => item.state === "warn")) return "warn";
  return "ok";
}

function countDelta(value, previous, unit) {
  if (previous == null) return "first check this visit";
  const delta = value - previous;
  if (!delta) return "unchanged since last check";
  const direction = delta > 0 ? "up" : "down";
  return direction + " " + Math.abs(delta) + " " + unit + " since last check";
}

function elapsedItem(item, now) {
  const startedAt = item.startedAt || (item.duration_ms != null ? now - Number(item.duration_ms) / 1000 : null);
  return {
    ...item,
    elapsed: startedAt ? Math.max(0, now - startedAt) : null,
    startedAt,
  };
}

function workerItems(status, now) {
  return (status.workers || [])
    .filter((worker) => ["running", "active"].includes(String(worker.status || "").toLowerCase()))
    .map((worker) => elapsedItem({
      key: "worker:" + (worker.pipeline_id || "") + ":" + worker.id,
      kind: "worker",
      state: String(worker.status || "running").toLowerCase() === "running" ? "running" : "idle",
      name: worker.title || worker.id || "Unnamed worker",
      model: worker.model,
      task: worker.title || worker.id || "Worker task",
      detail: worker.pipeline ? worker.pipeline + " · " + (worker.id || "") : (worker.id || ""),
      duration_ms: worker.duration_ms,
      worker,
    }, now));
}

function actionItems(snapshot) {
  const { status, knowledge, errors } = snapshot;
  const now = Number(status && status.time) || Date.now() / 1000;
  const actions = [];
  const services = status && status.services ? status.services : {};

  if (!status) {
    actions.push({
      key: "status-error",
      state: "error",
      what: "Dashboard status is unavailable",
      since: now,
      href: "#/swarm",
      resolve: "Open Swarm",
      detail: errors.status ? errors.status.message : "No status response recorded",
    });
  } else {
    for (const key of Object.keys(serviceLabels)) {
      const service = normalizeService(services[key]);
      if (!service || service.status === "online" || service.status === "unknown") continue;
      const state = service.status === "offline" ? "error" : "warn";
      const roleTag = roleTagForService(service);
      actions.push({
        key: "service:" + key,
        state,
        what: serviceLabels[key] + (service.storage_role === "client"
          ? (" cannot reach storage host (" + (service.host_name || "Master") + ")")
          : (" is " + labelForService(service).toLowerCase())),
        since: status.time,
        href: key === "code_index" ? "#/codeindex" : key === "worker_memory" ? "#/memory" : "#/skills",
        resolve: "Open " + serviceLabels[key].toLowerCase(),
        detail: (roleTag ? roleTag + " — " : "") + (service.error || "No healthy response recorded"),
      });
    }
  }

  if (status && status.observability && status.observability.loops_detected) {
    actions.push({
      key: "loop",
      state: "error",
      what: "A repeated tool-call loop is active",
      since: status.time,
      href: "#/swarm",
      resolve: "Open Swarm",
      detail: "The same tool input ran 3 or more times in 60 seconds.",
    });
  }

  const proposals = knowledge && Array.isArray(knowledge.queue) ? knowledge.queue : [];
  for (const proposal of proposals) {
    actions.push({
      key: "proposal:" + proposal.proposal_id,
      state: "warn",
      what: "Knowledge proposal: " + (proposal.text || proposal.proposal_id),
      since: proposal.received_at,
      proposalId: proposal.proposal_id || null,
      href: proposal.proposal_id ? "#/knowledge?id=" + encodeURIComponent(proposal.proposal_id) : "#/knowledge",
      resolve: "Review",
      detail: proposal.why || "Waiting for a decision",
    });
  }

  if (errors.knowledge) {
    actions.push({
      key: "knowledge-error",
      state: "error",
      what: "Knowledge Gate data is unavailable",
      since: now,
      href: "#/knowledge",
      resolve: "Open Knowledge gate",
      detail: errors.knowledge.message,
    });
  }

  const stuck = workerItems(status || { workers: [] }, now).filter((worker) => worker.elapsed >= STUCK_AFTER_S);
  for (const worker of stuck) {
    const id = worker.worker && worker.worker.id;
    actions.push({
      key: "worker:" + worker.key,
      state: "warn",
      what: "Worker running for " + V2.fmt.dur(worker.elapsed) + ": " + worker.name,
      since: worker.startedAt,
      href: "#/swarm?agent=" + encodeURIComponent(id || worker.name),
      resolve: "Inspect worker",
      detail: worker.model ? "Model " + worker.model : "No model was reported",
    });
  }

  return actions.sort((a, b) => {
    const rank = { error: 0, warn: 1 };
    return (rank[a.state] - rank[b.state]) || (a.since || 0) - (b.since || 0);
  });
}

async function fetchSnapshot(shared, opts) {
  const get = shared?.get || V2.api.get;
  const includeGoals = opts?.includeGoals !== false;
  const calls = {
    status: shared?.status ?? get("/api/status"),
    hierarchy: get("/api/hierarchy"),
    knowledge: get("/api/svc/knowledge/overview", { days: 1 }),
  };
  if (includeGoals) calls.goals = get("/api/svc/goals/list", { status: "open" });
  const keys = Object.keys(calls);
  const settled = await Promise.allSettled(Object.values(calls));
  // Keep each widget's last good response while another source retries; a partial poll must not blank the page.
  const snapshot = { status: null, hierarchy: null, knowledge: null, goals: null, errors: {} };
  settled.forEach((result, index) => {
    const key = keys[index];
    if (result.status === "fulfilled") snapshot[key] = result.value;
    else if (key === "goals") {
      // Project Goals are optional: never surface partial-data banners when absent or mocked.
      snapshot.goals = latestSnapshot && latestSnapshot.goals ? latestSnapshot.goals : null;
    } else {
      snapshot.errors[key] = result.reason instanceof Error ? result.reason : new Error("Request failed");
      snapshot[key] = latestSnapshot && latestSnapshot[key] ? latestSnapshot[key] : null;
    }
  });
  if (!snapshot.status && !snapshot.hierarchy && !snapshot.knowledge) {
    throw snapshot.errors.status || snapshot.errors.hierarchy || snapshot.errors.knowledge || new Error("No dashboard data returned");
  }
  return snapshot;
}

/* ── Running now: topology tree model ──────────────────────────────────────
 * Project → boss session → children. Subagents sit directly under the boss;
 * swarm pipeline workers and script tasks are grouped per pipeline below it.
 * Pending work appears because /api/hierarchy folds EVERY pipeline task
 * (running or pending) under its boss; /api/status workers is the fallback
 * when the hierarchy response is unavailable. /api/agent_graph holds no
 * pending tasks (it is derived from hook events only).
 * ──────────────────────────────────────────────────────────────────────── */

const collapsedProjects = loadSet(TREE_PROJ_KEY);
const collapsedPipelines = loadSet(TREE_PIPE_KEY);

function emptyCounts() {
  return { running: 0, pending: 0 };
}

function bumpCounts(counts, { state, terminal }) {
  if (terminal) return;
  if (state === "running") counts.running += 1;
  else if (state === "idle" || state === "warn") counts.pending += 1;
}

/** Map one node onto the row vocabulary (shape + word, DESIGN.md §3):
 * running / pending / blocked by dependency / failed / done. */
function classifyNode(node, waitingOn) {
  const status = String(node.status || "").toLowerCase();
  const kind = String(node.kind || node.type || "").toLowerCase();
  if (["cancelled", "handed_off", "skipped"].includes(status)) return { state: status === "cancelled" ? "error" : "idle", word: status.replace("_", " "), terminal: true };
  if (status === "failed" || status === "error") return { state: "error", word: "failed" };
  if (status === "completed" || status === "done" || status === "success" || status === "ok") return { state: "ok", word: "done" };
  if (["pending", "waiting", "queued"].includes(status)) {
    if ((node.depends_on || node.dependsOn)?.length && !waitingOn?.length) return { state: "idle", word: "pending" };
    if (waitingOn && waitingOn.length) return { state: "idle", word: "pending", waitingOn };
    // Nothing runs in this pipeline: a task queued here is stuck on its dependency.
    return { state: "warn", word: "blocked", blocked: true };
  }
  if (node.running || status === "running" || status === "active") return { state: "running", word: "running" };
  // Idle: this unit of work is over. Boss sessions stay open, so they read "idle", not "done".
  if (kind === "boss") return { state: "idle", word: "idle" };
  return { state: "ok", word: "done" };
}

function nodeLabel(node) {
  return String(node.label || node.title || node.id || "Unnamed").trim();
}

/** Focus id the Swarm page uses for its cards: boss → session_id, children → node_id || id.
 * A task that has not started yet has no card, so it anchors at its pipeline group instead. */
function linkForNode(node, rowKind, pipelineId, notStartedYet) {
  if (rowKind !== "boss" && notStartedYet && !node.node_id) {
    return {
      href: "#/swarm?agent=" + encodeURIComponent(pipelineId || node.pipeline_id || node.pipeline || ""),
      notStarted: true,
    };
  }
  const focusId = rowKind === "boss" ? (node.session_id || node.id) : (node.node_id || node.id);
  return { href: "#/swarm?agent=" + encodeURIComponent(focusId || ""), notStarted: false };
}

/** Full untruncated name for hover: workers read "<id>: <title>", bosses/subagents their full title. */
function fullName(node, rowKind) {
  const id = node.id == null ? "" : String(node.id);
  const title = node.title == null ? "" : String(node.title);
  if (rowKind === "worker" && id && title && title !== id && !title.startsWith(id + ":")) return id + ": " + title;
  return String(title || node.label || nodeLabel(node));
}

function buildTitle(node, info, link, opts, rowKind) {
  const parts = [fullName(node, rowKind)];
  if (node.model) parts.push("model " + node.model);
  if (link.notStarted) parts.push("Not started — queued in " + (opts.pipelineName || opts.pipelineId || "the pipeline"));
  if (info.waitingOn && info.waitingOn.length) parts.push("Waiting on " + info.waitingOn.join(", "));
  if (info.blocked) parts.push("Blocked by dependency — nothing is running in " + (opts.pipelineName || "this pipeline"));
  if (info.state === "running" && node.first_seen != null) parts.push("Since " + V2.fmt.abs(Number(node.first_seen)));
  if (info.state === "ok" && node.last_seen != null) parts.push("Last seen " + V2.fmt.abs(Number(node.last_seen)));
  return parts.join(" · ");
}

/** One leaf row (boss / subagent / swarm worker / script task).
 * Returns {row} or {hidden: true} once finished work aged out. */
function makeLeafRow(node, rowKind, now, opts) {
  const options = opts || {};
  const info = classifyNode(node, options.waitingOn);
  const lastSeen = node.last_seen != null ? Number(node.last_seen) : null;
  const waiting = info.state === "idle" && !info.blocked && !info.terminal;
  const finished = !waiting && info.state !== "running" && info.state !== "warn";
  if (finished && lastSeen && now - lastSeen > FINISHED_HIDE_S) return { hidden: true };

  const elapsed = info.state === "running"
    ? (node.duration_ms != null ? Math.max(0, Number(node.duration_ms) / 1000)
      : (node.first_seen != null ? Math.max(0, now - Number(node.first_seen)) : null))
    : null;
  const link = linkForNode(node, rowKind, options.pipelineId, waiting || info.blocked);
  const row = {
    key: options.key || ("row:" + String(node.id || nodeLabel(node))),
    kind: rowKind,
    harness: rowKind === "boss" ? node.harness : null,
    state: info.state,
    word: info.word,
    terminal: Boolean(info.terminal),
    label: nodeLabel(node),
    fullName: fullName(node, rowKind),
    model: node.model || null,
    elapsed,
    lastSeen,
    startedAt: node.first_seen != null ? Number(node.first_seen) : null,
    waitingOn: info.waitingOn || null,
    blocked: Boolean(info.blocked),
    href: link.href,
    notStarted: link.notStarted,
    title: buildTitle(node, info, link, options, rowKind),
  };
  if (rowKind === "worker") {
    row.pipelineId = options.pipelineId || node.pipeline_id || null;
  }
  return { row };
}

/** Group the swarm/script children of one boss (or the orphans of one project) by pipeline. */
function makePipelineGrouper(now, keyPrefix) {
  const groups = new Map();
  return {
    add(child) {
      const pipelineId = child.pipeline_id || child.pipeline || "";
      let group = groups.get(pipelineId);
      if (!group) {
        group = {
          key: keyPrefix + ":" + pipelineId,
          pipelineId,
          pipelineName: child.pipeline || pipelineId || "Pipeline",
          runningIds: [],
          children: [],
          hidden: 0,
          counts: emptyCounts(),
          raw: [],
        };
        groups.set(pipelineId, group);
      }
      if (String(child.status || "").toLowerCase() === "running" && child.id) group.runningIds.push(String(child.id));
      group.raw.push(child);
    },
    finish() {
      const out = [];
      for (const group of groups.values()) {
        const siblings = new Map(group.raw.map((t) => [String(t.id), t]));
        for (const child of group.raw) {
          const deps = child.depends_on || child.dependsOn;
          const waitingOn = deps?.length ? deps.filter((id) => !["completed", "done", "ok", "success"].includes(siblings.get(String(id))?.status))
            .map((id) => siblings.get(String(id))?.title || String(id)) : group.runningIds.filter((id) => id !== String(child.id));
          const made = makeLeafRow(child, "worker", now, {
            key: "row:" + group.pipelineId + ":" + child.id,
            pipelineId: group.pipelineId,
            pipelineName: group.pipelineName,
            waitingOn,
          });
          if (made.hidden) group.hidden += 1;
          else {
            group.children.push({ row: made.row, children: [], hidden: 0 });
            bumpCounts(group.counts, made.row);
          }
        }
        out.push({
          row: {
            key: group.key,
            kind: "pipeline",
            state: group.counts.running ? "running" : group.counts.pending ? "idle" : "ok",
            word: group.counts.running ? "running" : group.counts.pending ? "waiting" : "empty",
            label: group.pipelineName,
            title: group.pipelineName,
            fullName: group.pipelineName,
            sub: (group.pipelineId ? group.pipelineId + " · " : "") + group.children.length + " task" + (group.children.length === 1 ? "" : "s"),
            counts: group.counts,
            toggle: "pipeline",
            toggleId: group.pipelineId || "default",
          },
          children: group.children,
          hidden: group.hidden,
        });
      }
      return out;
    },
  };
}

function buildTree(snapshot, now) {
  const tree = { projects: [], hidden: 0, running: 0, pending: 0 };
  const hierarchy = snapshot.hierarchy;
  const statusWorkers = (snapshot.status && snapshot.status.workers) || [];
  const claimedWorkers = new Set();
  const wkey = (worker) => (worker.pipeline_id || worker.pipeline || "") + ":" + worker.id;

  // Claim every hierarchy worker FIRST: the per-project fallback below runs while
  // projects are still being walked and must not re-add another project's workers.
  for (const project of (hierarchy && hierarchy.projects) || []) {
    for (const boss of project.bosses || []) {
      for (const child of boss.children || []) {
        if (child.kind === "swarm" || child.kind === "script") claimedWorkers.add(wkey(child));
      }
    }
    for (const orphan of project.orphans || []) claimedWorkers.add(wkey(orphan));
  }

  if (!hierarchy) {
    // Hierarchy unavailable: still show every pipeline task from /api/status, grouped by pipeline.
    const grouper = makePipelineGrouper(now, "workers");
    for (const worker of statusWorkers) grouper.add(worker);
    const groups = grouper.finish();
    if (groups.length) {
      const counts = emptyCounts();
      for (const group of groups) {
        counts.running += group.row.counts.running;
        counts.pending += group.row.counts.pending;
        tree.hidden += group.hidden;
      }
      tree.projects.push({
        row: { key: "proj:workers", kind: "project", state: counts.running ? "running" : "idle", word: counts.running ? "running" : "waiting", label: "Pipeline workers", counts, toggle: "project", toggleId: "workers" },
        children: groups,
        hidden: 0,
      });
      tree.running = counts.running;
      tree.pending = counts.pending;
    }
    return tree;
  }

  for (const project of hierarchy.projects || []) {
    const proj = {
      row: { key: "proj:" + project.name, kind: "project", label: project.name, counts: emptyCounts(), toggle: "project", toggleId: project.name },
      children: [],
      hidden: 0,
    };
    const projCounts = proj.row.counts;

    /** Children of one boss: subagents inline, swarm/script tasks grouped per pipeline. */
    const bossChildren = (container, children) => {
      const grouper = makePipelineGrouper(now, "pipe");
      for (const child of children || []) {
        if (child.kind === "swarm" || child.kind === "script") {
          grouper.add(child);
        } else {
          const made = makeLeafRow(child, "subagent", now, { key: "row:" + (child.node_id || child.id) });
          if (made.hidden) container.hidden += 1;
          else {
            container.children.push({ row: made.row, children: [], hidden: 0 });
            bumpCounts(projCounts, made.row);
          }
        }
      }
      for (const group of grouper.finish()) {
        container.children.push(group);
        tree.hidden += group.hidden;
        projCounts.running += group.row.counts.running;
        projCounts.pending += group.row.counts.pending;
      }
    };

    for (const boss of project.bosses || []) {
      const bossNode = { row: null, children: [], hidden: 0 };
      bossChildren(bossNode, boss.children);
      const made = makeLeafRow(boss, "boss", now, { key: "boss:" + (boss.session_id || boss.id) });
      // A boss whose own work aged out still parents its live children — only hide it
      // when nothing under it is visible any more.
      if (made.hidden && !bossNode.children.length) {
        proj.hidden += 1;
        continue;
      }
      bossNode.row = made.row;
      proj.children.push(bossNode);
      if (!made.hidden) bumpCounts(projCounts, made.row);
    }

    const orphanGrouper = makePipelineGrouper(now, "orphan");
    for (const orphan of project.orphans || []) orphanGrouper.add(orphan);
    for (const group of orphanGrouper.finish()) {
      proj.children.push(group);
      projCounts.running += group.row.counts.running;
      projCounts.pending += group.row.counts.pending;
      tree.hidden += group.hidden;
    }

    // Workers /api/status reports but the hierarchy did not fold in (stale window,
    // boss dropped) still appear, marked so the two sources are never confused.
    const fallbackGrouper = makePipelineGrouper(now, "fallback");
    for (const worker of statusWorkers) {
      if (!claimedWorkers.has(wkey(worker))) fallbackGrouper.add(worker);
    }
    const fallbackGroups = fallbackGrouper.finish();
    if (fallbackGroups.length) {
      proj.children.push({
        row: { key: "note:" + project.name, kind: "note", label: "Also reported by /api/status, outside the agent graph", state: "idle", word: "info" },
        children: [],
        hidden: 0,
      });
      for (const group of fallbackGroups) {
        proj.children.push(group);
        projCounts.running += group.row.counts.running;
        projCounts.pending += group.row.counts.pending;
        tree.hidden += group.hidden;
      }
    }

    // A project whose every row aged out drops out; its hidden count stays in the note.
    if (proj.children.length) {
      // Aggregate shape+word for the project row from what is under it.
      proj.row.state = projCounts.running ? "running" : projCounts.pending ? "idle" : "ok";
      proj.row.word = projCounts.running ? "running" : projCounts.pending ? "waiting" : "clear";
      tree.projects.push(proj);
      tree.hidden += proj.hidden;
      tree.running += projCounts.running;
      tree.pending += projCounts.pending;
    } else {
      tree.hidden += proj.hidden;
    }
  }
  return tree;
}

/* ── Rendering ──────────────────────────────────────────────────────────── */

function appendText(parent, tag, className, text, title) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.textContent = text;
  if (title) node.title = title;
  parent.append(node);
  return node;
}

function makeLink(href, text, className) {
  const link = document.createElement("a");
  link.href = href;
  link.className = className || "";
  link.textContent = text;
  return link;
}

function metricCard(label, value, context, state) {
  const card = document.createElement("section");
  card.className = "ov-metric" + (state ? " is-" + state : "");
  appendText(card, "div", "ov-metric-label", label);
  appendText(card, "div", "kpi-value", V2.fmt.num(value));
  appendText(card, "div", "caption", context);
  return card;
}

function renderMetrics(root, snapshot, tree) {
  const status = snapshot.status || {};
  const workers = status.workers || [];
  const running = workers.filter((worker) => String(worker.status || "").toLowerCase() === "running").length;
  // "Queued work" counts the same pending rows the tree shows; fall back to the raw
  // /api/status count only when the hierarchy (which carries the pending rows) failed.
  const queued = snapshot.hierarchy ? tree.pending
    : workers.filter((worker) => ["pending", "queued", "waiting"].includes(String(worker.status || "").toLowerCase())).length;
  const proposals = snapshot.knowledge && Array.isArray(snapshot.knowledge.queue) ? snapshot.knowledge.queue.length : null;
  const services = status.services || {};
  const unhealthy = Object.values(services).filter((service) => service && service.status !== "online").length;
  const loops = status.observability && status.observability.loops_detected ? 1 : 0;
  const grid = document.createElement("div");
  grid.className = "ov-metrics";

  grid.append(
    metricCard("Running workers", running, countDelta(running, previousCounts && previousCounts.running, "worker"), running ? "running" : ""),
    metricCard("Queued work", queued, countDelta(queued, previousCounts && previousCounts.queued, "task"), queued ? "warn" : ""),
    metricCard("Knowledge proposals", proposals == null ? 0 : proposals, proposals == null ? "Knowledge Gate unavailable" : countDelta(proposals, previousCounts && previousCounts.proposals, "proposal"), proposals ? "warn" : ""),
    metricCard("Services not healthy", unhealthy, countDelta(unhealthy, previousCounts && previousCounts.unhealthy, "service"), unhealthy ? "error" : ""),
    metricCard("Active loop alerts", loops, loops ? "Inspect immediately" : "none in the last 5 min", loops ? "error" : "")
  );
  previousCounts = { running, queued, proposals, unhealthy };
  root.append(grid);
}

function makeButton(text, className) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = className;
  button.textContent = text;
  return button;
}

/** Inline Knowledge Gate triage: approve acts at once, reject is confirm()-gated. */
async function decideProposal(action, verdict, buttons, ctx, retry) {
  const id = action.proposalId;
  if (verdict === "reject") {
    const confirmed = await ctx.confirm({
      title: "Reject proposal?",
      body: "Discard “" + action.what.replace(/^Knowledge proposal: /, "") + "” (" + id + ")? It is recorded as boss_reject in the gate audit trail.",
      confirmLabel: "Reject proposal",
      cancelLabel: "Keep",
      danger: true,
    });
    if (!confirmed) return;
  }
  for (const button of buttons) button.disabled = true;
  try {
    await V2.api.post("/api/svc/knowledge/review", { proposal_id: id, verdict });
    ctx.toast((verdict === "approve" ? "Approved proposal " : "Rejected proposal ") + id);
    retry();
  } catch (error) {
    for (const button of buttons) button.disabled = false;
    ctx.toast("Could not " + verdict + " proposal " + id + ": " + ((error && error.message) || error), { kind: "error" });
  }
}

function renderActions(root, snapshot, actions, ctx, retry) {
  const panel = document.createElement("section");
  panel.className = "panel ov-actions";
  const head = document.createElement("div");
  head.className = "ov-section-head";
  appendText(head, "h2", "section-title", "Needs action");
  appendText(head, "span", "caption num", actions.length ? V2.fmt.num(actions.length) + " item" + (actions.length === 1 ? "" : "s") : "clear");
  panel.append(head);

  if (!actions.length) {
    const empty = document.createElement("div");
    empty.className = "ov-clear";
    appendText(empty, "strong", "", "Nothing needs you right now");
    const checked = snapshot.status && snapshot.status.time;
    appendText(empty, "span", "caption", checked ? "Last checked " + V2.fmt.rel(checked) : "Waiting for the first check");
    panel.append(empty);
  } else {
    const list = document.createElement("ul");
    list.className = "ov-action-list";
    for (const action of actions) {
      const item = document.createElement("li");
      item.className = "ov-action";
      item.append(V2.ui.status(action.state, action.state === "error" ? "Needs attention" : "Review"));
      const body = document.createElement("div");
      body.className = "ov-action-body";
      const whatEl = appendText(body, "span", "ov-action-what", action.what, action.what);
      if (action.what) whatEl.setAttribute("data-full-name", action.what);
      appendText(body, "span", "ov-action-detail", action.detail);
      item.append(body);
      const since = document.createElement("time");
      since.className = "ov-action-time";
      since.dateTime = action.since ? new Date(action.since * 1000).toISOString() : "";
      since.title = action.since ? V2.fmt.abs(action.since) : "Time unknown";
      since.textContent = action.since ? V2.fmt.rel(action.since) : "unknown";
      const triage = document.createElement("div");
      triage.className = "ov-triage";
      if (action.proposalId) {
        const approve = makeButton("Approve", "btn primary sm");
        const reject = makeButton("Reject", "btn sm");
        approve.addEventListener("click", () => decideProposal(action, "approve", [approve, reject], ctx, retry));
        reject.addEventListener("click", () => decideProposal(action, "reject", [approve, reject], ctx, retry));
        triage.append(approve, reject);
      }
      triage.append(makeLink(action.href, action.resolve, "ov-action-link"));
      item.append(since, triage);
      list.append(item);
    }
    panel.append(list);
  }
  root.append(panel);
}

/* ── Running now panel ──────────────────────────────────────────────────── */

function isCollapsed(kind, id) {
  return (kind === "project" ? collapsedProjects : collapsedPipelines).has(id);
}

function toggleCollapse(kind, id) {
  const set = kind === "project" ? collapsedProjects : collapsedPipelines;
  if (set.has(id)) set.delete(id);
  else set.add(id);
  saveSet(kind === "project" ? TREE_PROJ_KEY : TREE_PIPE_KEY, set);
}

function rowTimeText(row) {
  if (row.state === "running") return row.elapsed != null ? V2.fmt.dur(row.elapsed) : "—";
  if (row.state === "idle" && !row.blocked && !row.terminal) return "waiting";
  if (row.lastSeen != null) return V2.fmt.rel(row.lastSeen);
  return "—";
}

function rowMain(row) {
  const main = document.createElement("div");
  main.className = "ov-row-main";
  const label = appendText(main, "span", "ov-row-label", row.label);
  if (row.kind === "project") {
    label.title = row.label + " · " + row.counts.running + " running · " + row.counts.pending + " pending";
  } else if (row.kind === "note") {
    label.title = "Workers /api/status still reports that the hierarchy did not place under a boss";
  } else {
    label.title = row.title || row.fullName || row.label;
  }
  label.setAttribute("data-full-name", row.fullName || row.label);
  if (row.harness) {
    const name = { claude: "Claude Code", agy: "Antigravity", codex: "Codex", pi: "Pi", zcode: "ZCode", maki: "Maki" }[row.harness] || row.harness;
    appendText(main, "span", "sw-harness-badge", name, "Origin harness: " + name).setAttribute("data-harness", row.harness);
  }
  if (row.sub) appendText(main, "span", "ov-row-sub mono", row.sub, row.pipelineId || row.sub);
  if (row.blocked) {
    appendText(main, "span", "ov-row-sub", "Blocked by dependency — nothing is running in this pipeline", row.title);
  } else if (row.waitingOn && row.waitingOn.length) {
    const shown = row.waitingOn.slice(0, WAITING_ON_MAX).join(", ");
    const more = row.waitingOn.length - WAITING_ON_MAX;
    appendText(main, "span", "ov-row-sub",
      "Waiting on " + shown + (more > 0 ? " +" + more + " more" : ""),
      "Waiting on " + row.waitingOn.join(", "));
  } else if (row.notStarted) {
    appendText(main, "span", "ov-row-sub", "Not started — queued in this pipeline", row.title);
  }
  return main;
}

function renderTreeRow(row) {
  const li = document.createElement("li");
  if (row.kind === "note") {
    li.className = "ov-tree-note";
    appendText(li, "span", "caption", row.label);
    return li;
  }

  let el;
  if (row.toggle) {
    el = document.createElement("button");
    el.type = "button";
    el.className = "ov-row is-group";
    el.setAttribute("aria-expanded", String(!isCollapsed(row.toggle, row.toggleId)));
    const caret = appendText(el, "span", "ov-row-caret", isCollapsed(row.toggle, row.toggleId) ? "▸" : "▾");
    caret.setAttribute("aria-hidden", "true");
    el.addEventListener("click", () => {
      toggleCollapse(row.toggle, row.toggleId);
      repaintTree();
    });
  } else {
    el = makeLink(row.href, "", "ov-row");
  }
  el.classList.add("is-" + row.kind);
  el.setAttribute("data-ov-key", row.key);
  el.append(V2.ui.status(row.state, row.word));
  el.append(rowMain(row));
  if (row.model) {
    const model = appendText(el, "code", "ov-row-model", row.model);
    model.title = "Model " + row.model;
  }
  if (row.kind === "pipeline" && row.counts) {
    appendText(el, "span", "ov-row-time caption num", row.counts.running + " run · " + row.counts.pending + " wait");
  } else if (row.kind === "project" && row.counts) {
    appendText(el, "span", "ov-row-time caption num", row.counts.running + " running · " + row.counts.pending + " pending");
  } else if (row.kind !== "note") {
    const time = appendText(el, "time", "ov-row-time num", rowTimeText(row), row.lastSeen != null ? V2.fmt.abs(row.lastSeen) : "");
    if (row.state === "running" && row.startedAt != null) time.title = "Since " + V2.fmt.abs(row.startedAt);
    else if (row.waitingOn?.length) time.title = "Waiting on " + (row.waitingOn || []).join(", ");
  }
  li.append(el);
  return li;
}

function appendTreeChildren(parentUl, children) {
  for (const child of children) {
    const li = renderTreeRow(child.row);
    const expanded = !child.row.toggle || !isCollapsed(child.row.toggle, child.row.toggleId);
    if (child.children && child.children.length && expanded) {
      const sub = document.createElement("ul");
      sub.className = "ov-tree";
      appendTreeChildren(sub, child.children);
      li.append(sub);
    }
    parentUl.append(li);
  }
}

function paintTree(treeRoot, tree) {
  treeRoot.textContent = "";
  const list = document.createElement("ul");
  list.className = "ov-tree";
  appendTreeChildren(list, tree.projects);
  treeRoot.append(list);
  if (tree.hidden) {
    appendText(treeRoot, "p", "ov-tree-hidden caption num",
      tree.hidden + " finished hidden (older than 10 min)", "Done and idle agents finished in the last 10 minutes are still counted here");
  }
}

function repaintTree() {
  // Collapse toggles and the 5 s poll both rebuild the tree; keep the keyboard
  // position by re-focusing the row with the same stable data-ov-key.
  if (!currentTreeRoot || !lastTree) return;
  const active = document.activeElement;
  const key = active && active.closest && active.closest(".ov-tree-root")
    ? active.getAttribute("data-ov-key")
    : null;
  paintTree(currentTreeRoot, lastTree);
  if (key) {
    const again = currentTreeRoot.querySelector("[data-ov-key=\"" + CSS.escape(key) + "\"]");
    if (again) again.focus({ preventScroll: true });
  }
}

function renderRunning(root, tree) {
  const panel = document.createElement("section");
  panel.className = "panel ov-running";
  const head = document.createElement("div");
  head.className = "ov-section-head";
  appendText(head, "h2", "section-title", "Running now");
  const summary = V2.fmt.num(tree.running) + " running · " + V2.fmt.num(tree.pending) + " pending";
  appendText(head, "span", "caption num", tree.projects.length ? summary : "clear", "Running and pending agents, subagents and pipeline tasks");
  panel.append(head);

  const treeRoot = document.createElement("div");
  treeRoot.className = "ov-tree-root";
  panel.append(treeRoot);
  currentTreeRoot = treeRoot;
  lastTree = tree;

  if (!tree.projects.length) {
    const empty = document.createElement("div");
    empty.className = "ov-inline-empty";
    empty.textContent = tree.hidden
      ? "No active agents or workers. All " + tree.hidden + " recent items finished more than 10 minutes ago."
      : "No active agents or workers. New work appears here while it is running.";
    treeRoot.append(empty);
    if (tree.hidden) {
      appendText(treeRoot, "p", "ov-tree-hidden caption num", tree.hidden + " finished hidden (older than 10 min)");
    }
  } else {
    paintTree(treeRoot, tree);
  }
  root.append(panel);
}

const serviceShort = { worker_memory: "Memory", skill_resolver: "Skills", code_index: "Index" };
let servicesExpanded = false; // module toggle; auto-forced open while any service is degraded

function renderServices(root, snapshot) {
  const panel = document.createElement("section");
  panel.className = "panel ov-services";
  const head = document.createElement("div");
  head.className = "ov-section-head";
  appendText(head, "h2", "section-title", "Service health");
  appendText(head, "span", "caption", "Dashboard API and central services");
  panel.append(head);
  const tableWrap = document.createElement("div");
  tableWrap.className = "ov-service-table-wrap";
  const table = document.createElement("table");
  table.className = "ov-service-table";
  table.innerHTML = "<thead><tr><th scope=\"col\">Service</th><th scope=\"col\">Status</th><th scope=\"col\" class=\"num\">Latency</th><th scope=\"col\">Last check</th></tr></thead>";
  const body = document.createElement("tbody");
  const status = snapshot.status;
  const checkTime = status && status.time;
  const upstreamLatency = snapshot.upstreamLatency;
  const rows = [
    { key: "code_index", label: "Code index", service: normalizeService(status && status.services && status.services.code_index) },
    { key: "skill_resolver", label: "Skill resolver", service: normalizeService(status && status.services && status.services.skill_resolver) },
    { key: "worker_memory", label: "Worker memory", service: normalizeService(status && status.services && status.services.worker_memory) },
    { key: "upstream", label: "Upstream dashboard", service: status ? { status: "online", latency_ms: upstreamLatency } : null },
  ];
  const states = rows.map((row) => stateForService(row.service));
  const online = states.filter((state) => state === "ok").length;
  if (states.some((state) => state !== "ok")) servicesExpanded = true; // exceptions never wait for a click

  const sampleCentral = rows[0].service || rows[1].service || rows[2].service;
  const centralRoleTag = roleTagForService(sampleCentral);
  const peerCountSuffix = (sampleCentral && sampleCentral.storage_role === "host" && sampleCentral.peer_count > 0)
    ? (" · " + sampleCentral.peer_count + (sampleCentral.peer_count === 1 ? " peer" : " peers"))
    : "";

  const strip = document.createElement("div");
  strip.className = "ov-svc-strip";
  const summary = states.includes("error") ? "error" : online === rows.length ? "ok" : "warn";
  strip.append(V2.ui.status(summary, online + "/" + rows.length));
  appendText(strip, "span", "ov-svc-long", " services online");
  appendText(strip, "span", "ov-svc-short", " online");
  if (centralRoleTag) {
    appendText(
      strip,
      "span",
      "ov-svc-role caption",
      " · " + centralRoleTag + peerCountSuffix,
      sampleCentral && sampleCentral.host_url ? ("Central endpoint: " + sampleCentral.host_url) : ""
    );
  }
  const pills = ["worker_memory", "skill_resolver", "code_index"]
    .map((key) => rows.find((row) => row.key === key))
    .filter((row) => row.service && row.service.latency_ms != null)
    .map((row) => serviceShort[row.key] + " " + row.service.latency_ms + "ms")
    .join(" · ");
  if (pills) appendText(strip, "span", "ov-svc-pills caption num", pills, "Last-check latency per service");
  const toggle = makeButton("", "btn sm ov-svc-toggle");
  toggle.addEventListener("click", () => { servicesExpanded = !servicesExpanded; syncServices(); });
  strip.append(toggle);
  function syncServices() {
    toggle.textContent = servicesExpanded ? "Hide ▾" : "Details ▸";
    toggle.setAttribute("aria-expanded", String(servicesExpanded));
    tableWrap.hidden = !servicesExpanded;
  }

  for (const row of rows) {
    const tr = document.createElement("tr");
    appendText(tr, "td", "", row.label);
    const health = document.createElement("td");
    health.append(V2.ui.status(stateForService(row.service), labelForService(row.service)));
    tr.append(health);
    appendText(tr, "td", "num", row.service && row.service.latency_ms != null ? row.service.latency_ms + " ms" : "—");
    const checked = appendText(tr, "td", "", checkTime ? V2.fmt.rel(checkTime) : "Not checked", checkTime ? V2.fmt.abs(checkTime) : "");
    if (row.service && row.service.error) checked.title = row.service.error;
    body.append(tr);
  }
  table.append(body);
  tableWrap.append(table);
  panel.append(strip, tableWrap);
  syncServices();
  root.append(panel);
}

function renderErrors(root, errors, retry) {
  const failed = Object.keys(errors);
  if (!failed.length) return;
  const panel = document.createElement("section");
  panel.className = "ov-partial";
  panel.append(V2.ui.status("warn", "Partial data"));
  appendText(panel, "span", "secondary", "Could not refresh " + failed.map((key) => key === "knowledge" ? "Knowledge Gate" : key).join(", ") + ". The last available sections remain visible.");
  const button = document.createElement("button");
  button.className = "btn sm";
  button.type = "button";
  button.textContent = "Retry now";
  button.addEventListener("click", retry);
  panel.append(button);
  root.prepend(panel);
}

function renderGoals(root, snapshot, ctx, retry) {
  const list = Array.isArray(snapshot.goals && snapshot.goals.goals) ? snapshot.goals.goals : [];
  if (!list.length) return;
  const section = document.createElement("section");
  section.className = "ov-section ov-goals";
  section.setAttribute("aria-label", "Active project goals");
  const head = document.createElement("div");
  head.className = "ov-section-head";
  appendText(head, "h2", "", "Project Goals");
  appendText(head, "span", "secondary num", list.length + " open");
  section.append(head);

  const grid = document.createElement("div");
  grid.className = "ov-goal-list";
  for (const goal of list) {
    const prog = goal.progress || { percent: 0, completed: 0, total: 0, unblocked: [] };
    const pct = Math.max(0, Math.min(100, Number(prog.percent) || 0));
    const card = document.createElement("article");
    card.className = "ov-goal-card";

    const top = document.createElement("div");
    top.className = "ov-goal-top";
    const tone = goal.status === "blocked" ? "error" : goal.status === "paused" ? "warn" : goal.status === "done" ? "ok" : "running";
    top.append(V2.ui.status(tone, goal.status || "active"));
    appendText(top, "span", "ov-goal-project mono", goal.project || "project");
    appendText(top, "strong", "ov-goal-title", goal.title || goal.id);
    appendText(top, "span", "ov-goal-pct num", pct + "% (" + (prog.completed || 0) + "/" + (prog.total || 0) + ")");

    const bar = document.createElement("div");
    bar.className = "ov-goal-bar";
    bar.setAttribute("role", "progressbar");
    bar.setAttribute("aria-valuenow", String(pct));
    bar.setAttribute("aria-valuemin", "0");
    bar.setAttribute("aria-valuemax", "100");
    const fill = document.createElement("span");
    fill.className = "ov-goal-fill";
    fill.style.width = pct + "%";
    bar.append(fill);

    const sub = document.createElement("div");
    sub.className = "ov-goal-sub";
    const nextItem = Array.isArray(prog.unblocked) && prog.unblocked[0] ? prog.unblocked[0] : null;
    const summary = goal.status === "blocked" && goal.blocked_reason
      ? ("Blocked: " + goal.blocked_reason)
      : nextItem
        ? ("Next: " + nextItem.id + " — " + nextItem.title)
        : (prog.can_complete ? "Ready to close at 100%" : "In progress");
    appendText(sub, "span", "ov-goal-next", summary);
    const autoText = goal.auto_continue
      ? ("Auto · nudges " + (goal.nudges_sent || 0) + "/" + (goal.max_nudges || 5))
      : "Auto off";
    appendText(sub, "span", "ov-goal-auto", autoText);

    const extra = [];
    if (goal.description) {
      const desc = document.createElement("div");
      desc.className = "ov-goal-desc secondary";
      desc.style.fontSize = "12px";
      desc.style.marginTop = "4px";
      desc.textContent = String(goal.description).slice(0, 300);
      extra.push(desc);
    }
    if (Array.isArray(prog.quality_warnings) && prog.quality_warnings.length) {
      const warn = document.createElement("div");
      warn.className = "ov-goal-warn secondary";
      warn.style.fontSize = "11px";
      warn.style.marginTop = "4px";
      warn.textContent = "⚠ " + prog.quality_warnings.join(" · ");
      extra.push(warn);
    }
    if (Array.isArray(goal.milestones) && goal.milestones.length) {
      const details = document.createElement("details");
      details.className = "ov-goal-milestones";
      details.style.marginTop = "6px";
      const sum = document.createElement("summary");
      sum.style.cursor = "pointer";
      sum.style.fontSize = "12px";
      sum.textContent = "Milestones (" + goal.milestones.length + ")";
      details.append(sum);
      const ul = document.createElement("ul");
      ul.style.margin = "4px 0 0 14px";
      ul.style.padding = "0";
      ul.style.fontSize = "12px";
      const unbSet = new Set(Array.isArray(prog.unblocked_ids) ? prog.unblocked_ids : []);
      for (const m of goal.milestones) {
        const li = document.createElement("li");
        const glyph = (m.status === "done" || m.status === "verified") ? "✓"
          : m.status === "in_progress" ? "▶"
          : m.status === "blocked" ? "⛔"
          : m.status === "skipped" ? "–"
          : (unbSet.has(m.id) ? "○" : "⏳");
        const pipes = Array.isArray(m.pipeline_ids) && m.pipeline_ids.length ? (" [" + m.pipeline_ids.length + " pipe]") : "";
        const acc = m.acceptance ? (" · accept: " + String(m.acceptance).slice(0, 120)) : "";
        const ev = m.evidence ? (" · ev: " + String(m.evidence).slice(0, 100)) : "";
        li.textContent = glyph + " " + m.id + " (" + m.status + "): " + m.title + pipes + acc + ev;
        ul.append(li);
      }
      details.append(ul);
      extra.push(details);
    }

    const actions = document.createElement("div");
    actions.className = "ov-goal-actions";
    if (goal.owner_chat_sid) {
      const openLink = document.createElement("a");
      openLink.className = "btn sm ghost";
      openLink.href = "#/chat?s=" + encodeURIComponent(goal.owner_chat_sid);
      openLink.textContent = "Open Boss Chat";
      actions.append(openLink);

      const wakeBtn = document.createElement("button");
      wakeBtn.className = "btn sm";
      wakeBtn.type = "button";
      wakeBtn.textContent = "Wake Boss";
      wakeBtn.addEventListener("click", async () => {
        wakeBtn.disabled = true;
        try {
          await V2.api.post("/api/svc/goals/nudge", { goal_id: goal.id });
          if (V2.ui?.toast) V2.ui.toast("Woke Boss for " + (goal.title || goal.id));
          retry();
        } catch (err) {
          if (V2.ui?.toast) V2.ui.toast("Wake failed: " + (err?.message || err));
        } finally {
          wakeBtn.disabled = false;
        }
      });
      actions.append(wakeBtn);
    }
    const toggleBtn = document.createElement("button");
    toggleBtn.className = "btn sm ghost";
    toggleBtn.type = "button";
    const isPausedOrBlocked = goal.status === "paused" || goal.status === "blocked";
    toggleBtn.textContent = isPausedOrBlocked ? "Resume" : "Pause";
    toggleBtn.addEventListener("click", async () => {
      toggleBtn.disabled = true;
      try {
        await V2.api.post("/api/svc/goals/status", {
          goal_id: goal.id,
          action: isPausedOrBlocked ? "resume" : "pause",
        });
        retry();
      } catch (err) {
        if (V2.ui?.toast) V2.ui.toast("Goal update failed: " + (err?.message || err));
      } finally {
        toggleBtn.disabled = false;
      }
    });
    actions.append(toggleBtn);
    if (goal.status === "paused") {
      const goalName = goal.title || goal.id;
      const deleteBtn = document.createElement("button");
      deleteBtn.className = "btn sm danger";
      deleteBtn.type = "button";
      deleteBtn.textContent = "Delete";
      deleteBtn.setAttribute("aria-label", "Delete goal " + goalName);
      deleteBtn.addEventListener("click", async () => {
        if (deleteBtn.disabled) return;
        deleteBtn.disabled = true;
        const confirmed = await ctx.confirm({
          title: "Delete goal?",
          body: "Permanently delete “" + goalName + "” (" + goal.id + ")? This cannot be undone.",
          confirmLabel: "Delete goal",
          cancelLabel: "Keep",
          danger: true,
        });
        if (!confirmed) {
          deleteBtn.disabled = false;
          return;
        }
        toggleBtn.disabled = true;
        try {
          await V2.api.post("/api/svc/goals/delete", { goal_id: goal.id });
          ctx.toast("Deleted goal " + goalName);
          retry();
        } catch (error) {
          deleteBtn.disabled = false;
          toggleBtn.disabled = false;
          ctx.toast("Could not delete goal " + goalName + ": " + ((error && error.message) || error), { kind: "error" });
        }
      });
      actions.append(deleteBtn);
    }

    card.append(top, bar, sub, ...extra, actions);
    grid.append(card);
  }
  section.append(grid);
  root.append(section);
}

function render(snapshot, root, ctx, retry) {
  // The 5 s re-render replaces every node; remember the focused tree row so the
  // keyboard position survives the poll (restored by data-ov-key below).
  const active = document.activeElement;
  focusedRowKey = active && active.closest && active.closest(".ov-tree-root")
    ? active.getAttribute("data-ov-key")
    : null;

  root.textContent = "";
  root.className = "t-overview";
  currentTreeRoot = null;
  const now = Number(snapshot.status && snapshot.status.time) || Date.now() / 1000;
  const tree = buildTree(snapshot, now);
  const actions = actionItems(snapshot);
  renderMetrics(root, snapshot, tree);
  renderActions(root, snapshot, actions, ctx, retry);
  renderGoals(root, snapshot, ctx, retry);
  renderRunning(root, tree);
  renderServices(root, snapshot);
  renderErrors(root, snapshot.errors, retry);

  if (focusedRowKey && currentTreeRoot) {
    const again = currentTreeRoot.querySelector("[data-ov-key=\"" + CSS.escape(focusedRowKey) + "\"]");
    if (again) again.focus({ preventScroll: true });
  }
  focusedRowKey = null;
}

async function load(root, ctx, forceFreshness) {
  const seq = ++loadSequence;
  const startedAt = performance.now();
  const snapshot = await fetchSnapshot();
  snapshot.upstreamLatency = Math.max(0, Math.round(performance.now() - startedAt));
  if (seq !== loadSequence || root !== currentRoot) return snapshot;
  latestSnapshot = snapshot;
  render(snapshot, root, ctx, () => load(root, ctx, true).catch(() => {}));
  if (Object.keys(snapshot.errors).length) {
    ctx.setFreshness((snapshot.status && snapshot.status.time) || Date.now() / 1000, { stale: true });
    if (forceFreshness) throw snapshot.errors.status || snapshot.errors.hierarchy || snapshot.errors.knowledge;
  } else {
    ctx.setFreshness((snapshot.status && snapshot.status.time) || Date.now() / 1000);
  }
  return snapshot;
}

async function navSnapshot(shared) {
  // The shell asks while this route may be unmounted, so this must not reuse an old page snapshot.
  return fetchSnapshot(shared, { includeGoals: false });
}

V2.register({
  id: "overview",
  title: "Overview",
  group: "Now",
  keys: "o",
  purpose: "What is running, what is stuck, and what needs a decision right now.",
  mount(el, ctx) {
    currentRoot = el;
    ctx.setFreshness(null);
    if (ctx.actions) { // ponytail: single static action; clear-on-unmount not needed (shell wipes page-actions per tab)
      const chat = document.createElement("a");
      chat.className = "btn primary sm";
      chat.href = "#/chat?new=1";
      chat.textContent = "+ New chat";
      ctx.actions.append(chat);
    }
    const skeleton = V2.ui.skeleton(el, 5, "cards");
    const first = () => load(el, ctx, true).catch((error) => {
      if (!latestSnapshot) {
        el.textContent = "";
        V2.ui.error(el, { what: "Couldn't load the operational overview", why: error.message, onRetry: () => first().catch(() => {}) });
      }
      throw error;
    }).finally(() => skeleton.cancel());
    ctx.poll(first, POLL_MS);
  },
  unmount() {
    currentRoot = null;
    loadSequence += 1;
    currentTreeRoot = null;
    lastTree = null;
    focusedRowKey = null;
  },
  async navMeta(shared) {
    try {
      const snapshot = await navSnapshot(shared);
      const items = actionItems(snapshot);
      return items.length ? { text: String(items.length), state: worstState(items) } : { text: "0", state: "ok" };
    } catch {
      return { text: "offline", state: "error" };
    }
  },
});

})();

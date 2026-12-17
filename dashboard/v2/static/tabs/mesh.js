/* Network & Master tab (Req 10): this machine, join by invite, nodes table with master promotion. */
(function () {
  "use strict";

  const API = "/api/mesh/";
  let mountSeq = 0;
  let table = null;

  function get(sub) {
    return V2.api.get(API + sub);
  }
  function post(sub, body) {
    return V2.api.post(API + sub, body || {});
  }

  function el(tag, attrs) {
    const n = document.createElement(tag);
    const a = attrs || {};
    for (const k of Object.keys(a)) {
      const v = a[k];
      if (v == null) continue;
      if (k === "class") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k.indexOf("on") === 0) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v);
    }
    for (let i = 2; i < arguments.length; i++) {
      const c = arguments[i];
      if (c == null) continue;
      n.append(c.nodeType ? c : document.createTextNode(String(c)));
    }
    return n;
  }

  function field(label, inputEl) {
    return el("label", { class: "t-mesh-field" }, el("span", { class: "caption", text: label }), inputEl);
  }

  function input(ph, value, name) {
    const i = el("input", { class: "t-mesh-input", placeholder: ph, autocomplete: "off", spellcheck: "false" });
    if (value) i.value = value;
    if (name) i.name = name;
    i.addEventListener("input", () => { i.dataset.dirty = "1"; });
    return i;
  }

  function syncInput(inputEl, nextVal) {
    if (!inputEl || inputEl.dataset.dirty === "1" || document.activeElement === inputEl) return;
    inputEl.value = nextVal || "";
  }

  function card(title, desc) {
    const body = el("div", { class: "t-mesh-body" });
    return {
      body,
      node: el("section", { class: "panel t-mesh-card" },
        el("div", { class: "panel-title" },
          el("span", { text: title }),
          desc ? el("span", { class: "caption", text: desc }) : null),
        body),
    };
  }

  function roleChip(role) {
    if (role === "master") return V2.ui.status("ok", "MASTER");
    if (role === "peer") return V2.ui.status("running", "Peer");
    if (role === "standalone" || !role) return V2.ui.status("idle", "Standalone");
    return V2.ui.status("idle", String(role));
  }

  async function run(ctx, fn) {
    try {
      await fn();
    } catch (e) {
      ctx.toast((e && e.message) ? e.message : String(e), { kind: "error" });
    }
  }

  function buildForms(st, ctx) {
    st.kvBox = el("div", { class: "t-mesh-kv" });
    st.idI = input("node id");
    st.nameI = input("node name");
    st.urlI = input("http://host:19898");
    st.outBox = el("div", { class: "t-mesh-out" });

    st.initB = el("button", {
      type: "button",
      class: "btn primary",
      text: "Init as Master",
      onclick: () => run(ctx, async () => {
        await post("init", {
          node_id: st.idI.value.trim() || undefined,
          node_name: st.nameI.value.trim() || undefined,
          advertise_url: st.urlI.value.trim() || undefined,
        });
        delete st.idI.dataset.dirty;
        delete st.nameI.dataset.dirty;
        delete st.urlI.dataset.dirty;
        ctx.toast("Initialized this machine as Network Master.", { kind: "ok" });
        await load(ctx, st);
      }),
    });

    st.inviteB = el("button", {
      type: "button",
      class: "btn",
      text: "Create Invite",
      onclick: () => run(ctx, async () => {
        const inv = await post("invite", {});
        const exp = inv.expires_at ? V2.fmt.abs(inv.expires_at) : "1h";
        st.outBox.replaceChildren(
          el("pre", {
            class: "t-mesh-pre",
            text: `master_url: ${inv.master_url}\ninvite_token: ${inv.invite_token}\n(one-time token, expires ${exp})`,
          })
        );
        ctx.toast("Created one-time network invite token.", { kind: "ok" });
      }),
    });

    st.leaveB = el("button", {
      type: "button",
      class: "btn ghost sm",
      text: "Leave Network",
      onclick: () => run(ctx, async () => {
        const ok = await ctx.confirm({
          title: "Leave network?",
          body: "Disconnect this machine from the network and return to standalone local mode.",
          confirmLabel: "Leave Network",
          cancelLabel: "Stay",
          danger: true,
        });
        if (!ok || st.seq !== mountSeq) return;
        await post("leave", {});
        st.outBox.replaceChildren();
        ctx.toast("Left the network (now standalone).", { kind: "ok" });
        await load(ctx, st);
      }),
    });

    st.self.body.replaceChildren(
      st.kvBox,
      el("div", { class: "t-mesh-form" },
        field("Node ID", st.idI),
        field("Node Name", st.nameI),
        field("Advertise URL", st.urlI)),
      el("div", { class: "t-mesh-actions" }, st.initB, st.inviteB, st.leaveB),
      st.outBox
    );

    st.masterI = input("http://master-host:19898");
    st.tokenI = input("paste one-time invite token");
    st.joinIdI = input("node id");
    st.joinUrlI = input("http://this-host:19898");
    st.joinB = el("button", {
      type: "button",
      class: "btn primary",
      text: "Join Network",
      onclick: () => run(ctx, async () => {
        const masterUrl = st.masterI.value.trim();
        const inviteToken = st.tokenI.value.trim();
        if (!masterUrl || !inviteToken) {
          ctx.toast("Enter both Master URL and Invite Token.", { kind: "error" });
          return;
        }
        await post("join", {
          master_url: masterUrl,
          invite_token: inviteToken,
          node_id: st.joinIdI.value.trim() || undefined,
          node_name: (st.status && st.status.node_name) || undefined,
          advertise_url: st.joinUrlI.value.trim() || undefined,
        });
        st.tokenI.value = "";
        delete st.tokenI.dataset.dirty;
        delete st.joinIdI.dataset.dirty;
        delete st.joinUrlI.dataset.dirty;
        ctx.toast("Joined the SantaWork network.", { kind: "ok" });
        await load(ctx, st);
      }),
    });

    st.join.body.replaceChildren(
      el("div", { class: "t-mesh-form" },
        field("Master URL", st.masterI),
        field("Invite Token", st.tokenI),
        field("Node ID", st.joinIdI),
        field("Advertise URL", st.joinUrlI)),
      el("div", { class: "t-mesh-actions" }, st.joinB)
    );
  }

  function centralLabel(cs, masterName) {
    const raw = String(cs || "");
    if (raw === "local") return "Storage Host · Central store (Built-in SQLite + ONNX)";
    if (raw.startsWith("forwarded:")) {
      const target = masterName || raw.slice("forwarded:".length);
      return "Client · Uses " + target;
    }
    return "Local Storage · Stored on this machine";
  }

  function updateSelfAndJoin(st, s) {
    const isMaster = s.role === "master";
    const inNetwork = s.role !== "standalone";
    const masterDisplay = s.master_node_name || s.master_node_id;
    const masterText = s.master_node_id
      ? masterDisplay + (s.master_url ? " · " + s.master_url : "")
      : "—";
    const healthText = s.role !== "peer"
      ? (isMaster ? "local storage host" : "—")
      : (s.master_healthy ? "online (" + (s.master_latency_ms ?? 0) + " ms)" : (s.master_healthy === false ? "offline" : "probing"));

    st.kvBox.replaceChildren(
      el("div", null, el("div", { class: "caption", text: "Role" }), roleChip(s.role)),
      el("div", null, el("div", { class: "caption", text: "Epoch" }), el("div", { class: "num", text: String(s.master_epoch ?? 0) })),
      el("div", null, el("div", { class: "caption", text: "Central Services" }), el("div", { text: centralLabel(s.central_services, masterDisplay) })),
      el("div", null, el("div", { class: "caption", text: "Master" }), el("div", { class: "mono", text: masterText })),
      el("div", null, el("div", { class: "caption", text: "Master Health" }), el("div", { text: healthText }))
    );

    syncInput(st.idI, s.node_id);
    syncInput(st.nameI, s.node_name);
    syncInput(st.urlI, s.advertise_url);
    syncInput(st.joinIdI, s.node_id);
    syncInput(st.joinUrlI, s.advertise_url);

    st.initB.disabled = isMaster;
    st.inviteB.disabled = !isMaster;
    st.leaveB.disabled = !inNetwork;
    st.joinB.disabled = isMaster;
  }

  function renderNodes(st, s, ctx) {
    const rawNodes = [];
    const seen = new Set();
    const pushNode = (n) => {
      if (!n || !n.node_id || seen.has(n.node_id)) return;
      seen.add(n.node_id);
      rawNodes.push(n);
    };

    if (Array.isArray(s.nodes) && s.nodes.length) {
      for (const n of s.nodes) pushNode(n);
    } else {
      if (s.role !== "standalone") {
        pushNode({
          node_id: s.node_id,
          node_name: s.node_name || s.node_id,
          url: s.advertise_url,
          role: s.role,
          healthy: true,
          latency_ms: 0,
          agent_mail: "local",
        });
      }
      for (const p of (Array.isArray(s.peers) ? s.peers : [])) {
        const isM = p.node_id === s.master_node_id;
        pushNode({
          ...p,
          role: isM ? "master" : (p.role || "peer"),
          healthy: isM && s.master_healthy != null ? s.master_healthy : p.healthy,
          latency_ms: isM && s.master_latency_ms != null ? s.master_latency_ms : p.latency_ms,
        });
      }
      if (s.role === "peer" && s.master_node_id) {
        pushNode({
          node_id: s.master_node_id,
          node_name: s.master_node_name || s.master_node_id,
          url: s.master_url,
          role: "master",
          healthy: s.master_healthy,
          latency_ms: s.master_latency_ms,
          agent_mail: "master",
        });
      }
    }

    const viewedId = V2.meshViewNode || V2.gatewayNodeId || s.node_id;
    const rows = rawNodes.map((p) => ({
      id: p.node_id,
      name: (p.node_name || p.node_id)
        + (p.node_id === s.node_id ? " (this node)" : "")
        + (p.node_id === viewedId ? " · Viewing" : ""),
      url: p.url || "—",
      role: p.role === "master" ? "★ MASTER" : "Peer",
      isRowMaster: p.role === "master",
      health: p.healthy === true ? "online" : (p.healthy === false ? "offline" : "unknown"),
      latency: p.latency_ms == null ? "—" : p.latency_ms + " ms",
      mail: p.agent_mail || (p.url ? p.url.replace(/\/$/, "") + "/api/agents" : "—"),
    }));

    const isMaster = s.role === "master";
    const actions = [
      {
        label: "View Dashboard",
        onRun: (row) => {
          if (typeof V2.switchMeshNode === "function") {
            V2.switchMeshNode(row.id, V2.gatewayNodeId);
          }
        },
      },
      {
        label: "Make Master",
        onRun: (row) => run(ctx, async () => {
          if (row.isRowMaster) {
            ctx.toast(`${row.id} is already Master.`, { kind: "info" });
            return;
          }
          await post("set-master", { target_node_id: row.id, force: false });
          ctx.toast(`Promoted ${row.id} to Network Master.`, { kind: "ok" });
          await load(ctx, st);
        }),
      },
    ];
    if (!isMaster && s.role === "peer") {
      actions.push({
        label: "Force Takeover (This Machine)",
        danger: true,
        onRun: () => run(ctx, async () => {
          const ok = await ctx.confirm({
            title: "Force Master takeover?",
            body: "Use this only when the current Master is unreachable. This increments master_epoch and promotes this machine to Master.",
            confirmLabel: "Force Takeover",
            cancelLabel: "Cancel",
            danger: true,
          });
          if (!ok || st.seq !== mountSeq) return;
          await post("set-master", { target_node_id: s.node_id, force: true });
          ctx.toast("This machine is now Network Master.", { kind: "ok" });
          await load(ctx, st);
        }),
      });
    }

    if (table) {
      table.destroy();
      table = null;
    }
    table = V2.ui.table(st.nodes.body, {
      name: "mesh-nodes",
      rowKey: (r) => r.id,
      columns: [
        { key: "name", label: "Node" },
        { key: "url", label: "URL", mono: true },
        { key: "role", label: "Role" },
        {
          key: "health",
          label: "Health",
          render: (r) => V2.ui.status(r.health === "online" ? "ok" : r.health === "offline" ? "error" : "idle", r.health),
        },
        { key: "latency", label: "Latency", align: "right", mono: true },
        { key: "mail", label: "Agent Mail", mono: true },
      ],
      rows,
      rowActions: actions,
      emptyState: {
        title: s.role === "standalone" ? "Not in a network" : "No peers yet",
        body: s.role === "standalone"
          ? "Click “Init as Master” above to start a network on this machine, or paste an invite from another SantaWork Master."
          : "Click “Create Invite” above and paste the invite URL + token on another SantaWork machine.",
      },
    });
  }

  async function load(ctx, st) {
    const sk = !st.loaded ? V2.ui.skeleton(st.nodes.body, 3, "table") : null;
    try {
      const s = await get("status");
      if (sk) sk.cancel();
      if (st.seq !== mountSeq) return;
      st.status = s;
      st.loaded = true;
      updateSelfAndJoin(st, s);
      renderNodes(st, s, ctx);
      ctx.setFreshness && ctx.setFreshness(Date.now() / 1000);
    } catch (e) {
      if (sk) sk.cancel();
      if (st.seq !== mountSeq) return;
      if (!st.loaded) {
        st.nodes.body.replaceChildren();
        V2.ui.error(st.nodes.body, {
          what: "Network status unavailable",
          why: (e && e.message) || String(e),
          onRetry: () => { load(ctx, st).catch(() => {}); },
        });
      }
      throw e;
    }
  }

  function mount(elRoot, ctx) {
    const seq = ++mountSeq;
    const st = { seq, loaded: false, status: null };
    const grid = el("div", { class: "t-mesh-grid" });
    st.self = card("This Machine", "node identity, role and central services");
    st.join = card("Join Existing Network", "paste a one-time invite from the master");
    st.nodes = card("Network Nodes", "health, agent mail and master promotion");
    grid.append(st.self.node, st.join.node);
    elRoot.replaceChildren(grid, st.nodes.node);
    buildForms(st, ctx);
    ctx.poll(() => load(ctx, st), 5000);
  }

  function unmount() {
    mountSeq += 1;
    if (table) {
      table.destroy();
      table = null;
    }
  }

  V2.register({
    id: "mesh",
    title: "Network & Master",
    group: "Network",
    keys: "n",
    purpose: "Multi-machine SantaWork network: master role, invites, central service routing and node health.",
    mount,
    unmount,
  });
})();

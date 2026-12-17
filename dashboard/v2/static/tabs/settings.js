/* Settings tab: Mod Connect URLs, response language, Network Config Sync, remote access & auto-tunnel
 * (Tailscale Funnel / Cloudflare Tunnel), Jev decision model, Supported Harness Mods, Code Index watcher
 * folders/auto-add + Memory Reorganize (no Telegram, no launchd). 100% English UI. */
(function () {
  "use strict";

  const API = "/api/svc/settings/overview";
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const post = (url, body) => V2.api.post(url, body);
  let root = null;
  let ctxRef = null;
  let authUrl = "";

  function notify(msg, kind) {
    ctxRef?.toast?.(msg, { kind: kind || "info" });
  }

  /* V2.copyText with a textarea/execCommand fallback so Copy ALWAYS works. */
  async function copyOne(text, okMsg) {
    try {
      if (V2.copyText) await V2.copyText(text);
      else throw new Error("no V2.copyText");
    } catch (e) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.append(ta);
      ta.select();
      let ok = false;
      try { ok = document.execCommand("copy"); } catch (e2) { ok = false; }
      ta.remove();
      if (!ok) { notify("Copy blocked — select the text manually", "error"); return; }
    }
    notify(okMsg || "Copied.", "ok");
  }

  function chk(id, label, on) {
    return `<label class="st-toggle"><input type="checkbox" data-k="${id}" ${on ? "checked" : ""}> ${esc(label)}</label>`;
  }

  function copyBtn(act, label) {
    return `<button type="button" class="btn sm" data-act="${act}">${esc(label || "Copy")}</button>`;
  }

  const SYNC_DOMAINS = [
    ["custom_providers", "Sync Custom Providers"],
    ["ignore_list", "Sync Model Ignore List"],
    ["cards", "Sync Model Cards & Pools"],
  ];

  function syncDim() {
    const sec = root && root.querySelector("#st-mesh-sync");
    if (!sec) return;
    const on = sec.querySelector('[data-k="enabled"]').checked;
    sec.querySelectorAll(".st-sync-domain").forEach((lab) => {
      lab.classList.toggle("st-dim", !on);
      lab.querySelector("input").disabled = !on;
    });
  }

  function render(d) {
    const m = d.mod_connect || {}, pref = d.preferences || {}, jev = d.jev || {};
    const t = d.tunnel || {}, ts = t.tailscale || {}, cf = t.cloudflare || {};
    const ra = d.remote_auth || {};
    const ms = d.mesh_sync || {};
    const on = (k) => ms[k] !== false;
    const role = ms.role || "standalone";
    const meshCaption = role === "standalone"
      ? "Standalone — join a network in Network & Master to sync across machines"
      : `Active (${role}) · ${ms.peer_count ?? 0} peer(s) in network`;
    const syncDomains = SYNC_DOMAINS.map(([k, l]) =>
      `<label class="st-toggle st-sync-domain"><input type="checkbox" data-k="${k}" ${on(k) ? "checked" : ""}> ${esc(l)}</label>`).join("");
    const mods = Array.isArray(d.mods) ? d.mods : [];
    const modRows = mods.map((m) => {
      const modBadge = m.mod_installed
        ? `<span class="st-badge ok">● Installed</span>`
        : `<span class="st-badge idle">○ Not installed</span>`;
      const cliBadge = m.cli_installed
        ? `<span class="st-badge ok">Detected</span>`
        : `<span class="st-badge warn">CLI not found</span>`;
      return `<tr>
        <td><strong>${esc(m.name)}</strong> <span class="caption mono">${esc(m.slash_prefix || "")}</span></td>
        <td>${cliBadge}</td>
        <td>${modBadge}</td>
        <td class="mono caption" title="${esc(m.details || m.target_path)}">${esc(m.target_path)}</td>
        <td class="st-actions">
          <button type="button" class="btn sm ${m.mod_installed ? "" : "primary"}" data-act="mod-add" data-p="${esc(m.id)}">${m.mod_installed ? "Add / Sync Mod" : "Add Mod"}</button>
          <button type="button" class="btn sm danger" data-act="mod-remove" data-p="${esc(m.id)}" ${m.mod_installed ? "" : "disabled"}>Remove Mod</button>
        </td>
      </tr>`;
    }).join("");
    const w = d.codeindex_watcher || {}, r = d.memory_reorganize || {}, s = r.settings || {};
    const supported = pref.supported_languages || ["English"];
    const curLang = pref.response_language || "English";
    const isCustomLang = Boolean(curLang && !supported.includes(curLang));
    const langs = supported.map((l) =>
      `<option value="${esc(l)}" ${!isCustomLang && l === curLang ? "selected" : ""}>${esc(l)}</option>`).join("");
    const jevPresets = [["opencode", "OpenCode Free — jev-1.13-free (Default)"], ["gemini", "Gemini Decision 2 — gemini-decision-2"],
      ["typesafe", "TypeSafe Direct — jev-latest"],
      ["vercel", "Vercel AI Gateway — typesafe-ai/jev"], ["custom", "Custom"]].map(([v, l]) =>
      `<option value="${v}" ${v === (jev.provider || "opencode") ? "selected" : ""}>${l}</option>`).join("");
    const keyHint = jev.has_api_key ? "•••••••• (saved)"
      : ((jev.provider || "opencode") === "opencode" ? "public (OpenCode free tier)" : "Google / provider API key");
    const bindStatus = t.provider === "cloudflare"
      ? (cf.account_bound ? "Cloudflare account bound (cert.pem found)" : "Cloudflare account not bound yet")
      : (ts.account ? `Tailscale account: ${esc(ts.account)}` : "Tailscale account not bound yet");
    const rows = (w.folders || []).map((f) => `<tr>
        <td class="mono" title="${esc(f.path)}">${esc(f.path)}</td><td>${esc(f.project_id)}</td><td>${esc(f.added_by)}</td>
        <td class="st-${esc(f.status)}">${esc(f.status)}${f.last_error ? " — " + esc(f.last_error) : ""}</td>
        <td class="num">${esc(f.files_indexed ?? 0)}</td>
        <td class="st-actions"><button type="button" class="btn sm" data-act="sync" data-p="${esc(f.project_id)}">Sync Now</button>
            <button type="button" class="btn sm danger" data-act="remove" data-p="${esc(f.project_id)}">Remove</button></td></tr>`).join("");
    const runs = (r.runs || []).map((x) => `<tr><td class="mono">${esc(x.run_id)}</td><td>${esc(x.mode)}</td><td class="num">${esc(x.rows)}</td>
        <td class="mono">${esc(JSON.stringify(x.counts || {}))}</td><td class="num">${esc(x.applied)}</td><td class="num">${esc(x.fact_loss)}</td>
        <td><button type="button" class="btn sm" data-act="restore" data-p="${esc(x.run_id)}">Restore Snapshot</button></td></tr>`).join("");
    root.innerHTML = `<div class="st-wrap">
      <section class="panel st-card" id="st-mod"><div class="panel-title"><span>Mod Connection URLs</span><span class="caption">connect a SantaWork mod to this server</span></div>
        <table class="st-table"><tbody>
          <tr><td>Local Mod Connect URL</td><td class="mono st-url" id="st-url-local">${esc(m.local_url)}</td><td class="st-actions">${copyBtn("copy-local")}</td></tr>
          <tr><td>LAN / Network URL</td><td class="mono st-url" id="st-url-lan">${esc(m.lan_url)}</td><td class="st-actions">${copyBtn("copy-lan")}</td></tr>
          <tr><td>Active Remote URL</td><td class="mono st-url" id="st-url-remote">${esc(m.remote_url || "(none — start a tunnel below)")}</td><td class="st-actions">${copyBtn("copy-remote")}</td></tr>
          <tr><td>CLI install snippet</td><td class="mono st-url" id="st-url-cmd">${esc(m.install_cmd)}</td><td class="st-actions">${copyBtn("copy-cmd")}</td></tr>
        </tbody></table>
      </section>
      <section class="panel st-card" id="st-lang"><div class="panel-title"><span>Human Response Language</span><span class="caption">language used when talking to you</span></div>
        <div class="st-row">
          <label class="st-label"><span class="caption">Response language</span>
            <select class="st-input" id="st-lang-sel" data-k="response_language">${langs}<option value="__custom__" ${isCustomLang ? "selected" : ""}>Custom…</option></select></label>
          <label class="st-label st-custom ${isCustomLang ? "" : "st-hidden"}">
            <span class="caption">Custom language</span><input class="st-input" id="st-lang-custom" placeholder="e.g. Italian" value="${esc(isCustomLang ? curLang : "")}"></label>
          <button type="button" class="btn primary" data-act="save-lang">Save Language</button>
        </div>
      </section>
      <section class="panel st-card" id="st-mesh-sync"><div class="panel-title"><span>Network Config Sync</span><span class="caption">${esc(meshCaption)}</span></div>
        ${ms.error ? `<p class="st-err">${esc(ms.error)}</p>` : ""}
        ${ms.last_sync_error ? `<p class="st-err">Last sync error: ${esc(ms.last_sync_error)}</p>` : ""}
        <div class="st-row">${chk("enabled", "Enable Network Sync (all machines converge on edit)", on("enabled"))}</div>
        <div class="st-row">${syncDomains}</div>
        <div class="st-row"><button type="button" class="btn primary" data-act="save-mesh-sync">Save Sync Settings</button>
          <button type="button" class="btn" data-act="mesh-sync-now">Sync Now</button></div>
      </section>
      <section class="panel st-card" id="st-tunnel"><div class="panel-title"><span>Remote Access &amp; Auto-Tunnel</span><span class="caption">Tailscale Funnel / Cloudflare Tunnel</span></div>
        ${t.last_error ? `<p class="st-err">${esc(t.last_error)}</p>` : ""}
        ${t.enable_url ? `<p class="st-err">Enable funnel first: <a href="${esc(t.enable_url)}" target="_blank" rel="noopener">${esc(t.enable_url)}</a></p>` : ""}
        <div class="st-row">
          <label class="st-label"><span class="caption">Provider</span>
            <select class="st-input" id="st-tun-provider">
              <option value="tailscale" ${t.provider === "tailscale" ? "selected" : ""}>Tailscale Funnel</option>
              <option value="cloudflare" ${t.provider === "cloudflare" ? "selected" : ""}>Cloudflare Tunnel</option>
              <option value="none" ${!t.provider || t.provider === "none" ? "selected" : ""}>None</option>
            </select></label>
          ${chk("auto_start", "Auto-start tunnel with the server", t.auto_start)}
          <label class="st-label"><span class="caption">Cloudflare mode</span>
            <select class="st-input" id="st-tun-mode">
              <option value="quick" ${t.cloudflare_mode === "quick" ? "selected" : ""}>Quick Tunnel — Instant *.trycloudflare.com</option>
              <option value="token" ${t.cloudflare_mode === "token" ? "selected" : ""}>Zero-Trust Token</option>
              <option value="account" ${t.cloudflare_mode === "account" ? "selected" : ""}>Account Named Tunnel</option>
            </select></label>
          <label class="st-label"><span class="caption">Zero-Trust token</span><input class="st-input" id="st-tun-token" type="password" placeholder="eyJhIjoi…" autocomplete="off"></label>
          <label class="st-label"><span class="caption">Named tunnel</span><input class="st-input" id="st-tun-name" placeholder="tunnel-name" value="${esc(t.tunnel_name || "")}"></label>
        </div>
        <div class="st-row"><span class="caption">Account binding: ${esc(bindStatus)}</span>
          <button type="button" class="btn" data-act="bind-ts">Bind Tailscale Account</button>
          <button type="button" class="btn" data-act="bind-cf">Bind Cloudflare Account</button>
          <button type="button" class="btn" data-act="install-cf">Install cloudflared</button></div>
        ${authUrl ? `<p class="st-ready">Open to bind your account: <a href="${esc(authUrl)}" target="_blank" rel="noopener">${esc(authUrl)}</a></p>` : ""}
        <div class="st-row">
          <button type="button" class="btn primary" data-act="tun-save">Save Tunnel Settings</button>
          <button type="button" class="btn" data-act="tun-start">Start Tunnel</button>
          <button type="button" class="btn danger" data-act="tun-stop">Stop Tunnel</button>
          <button type="button" class="btn" data-act="refresh">Refresh Tunnel Status</button>
        </div>
        <table class="st-table"><tbody>
          <tr><td>Public URL</td><td class="mono st-url" id="st-url-pub">${esc(t.public_url || "(tunnel not running)")}</td>
              <td class="st-actions">${copyBtn("copy-pub", "Copy Remote URL")}</td></tr>
          <tr><td>Remote Access Token</td><td class="mono st-url" id="st-url-token">${esc(ra.access_token || "")}</td>
              <td class="st-actions">${copyBtn("copy-token")}<button type="button" class="btn sm" data-act="rotate-token">Rotate Token</button></td></tr>
        </tbody></table>
        <pre class="st-out" id="st-tun-out" aria-live="polite"></pre>
      </section>
      <section class="panel st-card" id="st-jev"><div class="panel-title"><span>Jev Decision Model</span><span class="caption">category picker for pinned job routing</span></div>
        <div class="st-row">
          <label class="st-label"><span class="caption">Preset</span>
            <select class="st-input" id="st-jev-preset" data-k="provider">${jevPresets}</select></label>
          <label class="st-label"><span class="caption">Endpoint URL</span>
            <input class="st-input st-wide" id="st-jev-endpoint" placeholder="https://…/systemone" value="${esc(jev.endpoint || "")}"></label>
          <label class="st-label"><span class="caption">Model ID</span>
            <input class="st-input" id="st-jev-model" placeholder="jev-1.13-free" value="${esc(jev.model || "")}"></label>
          <label class="st-label"><span class="caption">API Key (optional${jev.has_api_key ? ", one is saved" : ""})</span>
            <input class="st-input" id="st-jev-key" type="password" placeholder="${esc(keyHint)}" autocomplete="off"></label>
        </div>
        <div class="st-row"><button type="button" class="btn primary" data-act="jev-save">Save Jev Config</button>
          <button type="button" class="btn" data-act="jev-test">Test Jev</button></div>
        <pre class="st-out" id="st-jev-out" aria-live="polite"></pre>
      </section>
      <section class="panel st-card" id="st-mods"><div class="panel-title"><span>Supported Harness Mods</span><span class="caption">add or remove SantaWork hooks, skills &amp; plugins per harness</span></div>
        ${d.mods && d.mods.error ? `<p class="st-err">${esc(d.mods.error)}</p>` : ""}
        <table class="st-table">
          <thead><tr><th>Harness</th><th>CLI</th><th>Status</th><th>Target</th><th></th></tr></thead>
          <tbody>${modRows || '<tr><td colspan="5" class="caption">No harnesses configured</td></tr>'}</tbody>
        </table>
        <div class="st-row"><button type="button" class="btn" data-act="cli-models-sync">Auto-Set Pi &amp; Maki CLI Model Lists</button>
          <span class="caption">writes active models to ~/.pi/agent/models.json and ~/.config/maki/init.lua</span></div>
      </section>
      <section class="panel st-card" id="st-watch"><div class="panel-title"><span>Code Index Watcher</span><span class="caption">built-in async folder watcher &amp; auto-add (non-blocking, no launchd plist)</span></div>
        ${w.error ? `<p class="st-err">${esc(w.error)}</p>` : ""}
        <div class="st-row">${chk("enabled", "Enable watcher", w.enabled)}
          ${chk("auto_add_active_projects", "Auto-add active project folders", w.auto_add_active_projects)}
          ${chk("auto_discover_roots", "Auto-discover project roots", w.auto_discover_roots)}</div>
        <label class="st-label"><span class="caption">Scan roots (one folder path per line)</span><textarea class="st-input" data-k="scan_roots" rows="2" aria-label="Scan roots">${esc((w.scan_roots || []).join("\n"))}</textarea></label>
        <div class="st-row"><button type="button" class="btn primary" data-act="save-watch">Save watcher settings</button></div>
        <form class="st-row" data-form="add"><input class="st-input" name="path" placeholder="/path/to/project" aria-label="Folder path" required>
          <input class="st-input" name="project_id" placeholder="project_id (optional)" aria-label="Project id"><button type="submit" class="btn">+ Add Folder</button></form>
        <table class="st-table"><thead><tr><th>Path</th><th>Project</th><th>Added by</th><th>Status</th><th>Files</th><th></th></tr></thead>
          <tbody>${rows || '<tr><td colspan="6" class="caption">No watched folders yet</td></tr>'}</tbody></table>
      </section>
      <section class="panel st-card" id="st-reorg"><div class="panel-title"><span>Memory Reorganize</span><span class="caption">built-in CPU deduplication &amp; snapshots (no Telegram)</span></div>
        ${r.error ? `<p class="st-err">${esc(r.error)}</p>` : ""}
        <div class="st-row">${chk("auto_enabled", "Auto-reorganize", s.auto_enabled)}
          <label>Interval (hours) <input class="st-input st-num" type="number" min="0.25" step="0.25" data-k="interval_hours" value="${esc(s.interval_hours ?? 24)}"></label>
          <label>Similarity threshold <input class="st-input st-num" type="number" min="0.5" max="1" step="0.01" data-k="similarity_threshold" value="${esc(s.similarity_threshold ?? 0.92)}"></label></div>
        <div class="st-row"><button type="button" class="btn primary" data-act="save-reorg">Save schedule</button>
          <button type="button" class="btn" data-act="preview">Dry-Run Preview</button><button type="button" class="btn danger" data-act="apply">Reorganize Now</button></div>
        <pre class="st-out" aria-live="polite"></pre>
        <table class="st-table"><thead><tr><th>Run</th><th>Mode</th><th>Rows</th><th>Ops</th><th>Applied</th><th>Kept (fact_loss)</th><th></th></tr></thead>
          <tbody>${runs || '<tr><td colspan="7" class="caption">No runs yet</td></tr>'}</tbody></table>
      </section>
    </div>`;
    syncDim();
  }

  function vals(sec) {
    const out = {};
    sec.querySelectorAll("[data-k]").forEach((el) => {
      out[el.dataset.k] = el.type === "checkbox" ? el.checked : el.type === "number" ? Number(el.value)
        : el.dataset.k === "scan_roots" ? el.value.split("\n").map((x) => x.trim()).filter(Boolean) : el.value;
    });
    return out;
  }

  function tunnelBody() {
    return {
      provider: root.querySelector("#st-tun-provider").value,
      auto_start: !!root.querySelector('[data-k="auto_start"]')?.checked,
      cloudflare_mode: root.querySelector("#st-tun-mode").value,
      cloudflare_token: root.querySelector("#st-tun-token").value.trim(),
      tunnel_name: root.querySelector("#st-tun-name").value.trim(),
    };
  }

  async function askConfirm(opts) {
    if (ctxRef && ctxRef.confirm) return ctxRef.confirm(opts);
    return true;
  }

  async function act(e) {
    const b = e.target.closest("button[data-act]");
    if (!b || !root) return;
    const a = b.dataset.act, p = b.dataset.p, out = root.querySelector("#st-tun-out");
    const jevOut = root.querySelector("#st-jev-out");
    b.disabled = true;
    try {
      if (a.startsWith("copy-")) {
        const map = { "copy-local": "st-url-local", "copy-lan": "st-url-lan", "copy-remote": "st-url-remote",
                      "copy-cmd": "st-url-cmd", "copy-pub": "st-url-pub", "copy-token": "st-url-token" };
        const node = root.querySelector("#" + map[a]);
        await copyOne(node ? node.textContent : "", a === "copy-token" ? "Token copied." : "Copied.");
      } else if (a === "save-lang") {
        const sel = root.querySelector("#st-lang-sel");
        const language = sel.value === "__custom__"
          ? root.querySelector("#st-lang-custom").value.trim() : sel.value;
        await post("/api/svc/settings/preferences", { response_language: language });
        notify(`Saved response language: ${language}`, "ok");
        await load();
      } else if (a === "bind-ts") {
        const res = await post("/api/svc/settings/tunnel_tailscale_login", {});
        authUrl = (res && res.result && res.result.auth_url) || "";
        notify(authUrl ? "Open the Tailscale auth link to bind your account." : (res.result && res.result.error) || "No auth URL returned.", authUrl ? "ok" : "error");
        await load();
      } else if (a === "bind-cf") {
        const res = await post("/api/svc/settings/tunnel_cloudflare_login", {});
        authUrl = (res && res.result && res.result.auth_url) || "";
        notify(authUrl ? "Open the Cloudflare auth link to bind your account." : (res.result && res.result.account_bound) ? "Cloudflare account already bound." : "No auth URL returned.", authUrl || (res.result && res.result.account_bound) ? "ok" : "error");
        await load();
      } else if (a === "install-cf") {
        const res = await post("/api/svc/settings/tunnel_install_cloudflared", {});
        notify("cloudflared installed: " + ((res && res.result && res.result.path) || ""), "ok");
      } else if (a === "tun-save") {
        await post("/api/svc/settings/tunnel_configure", tunnelBody());
        notify("Saved tunnel settings.", "ok");
        await load();
      } else if (a === "tun-start") {
        const res = await post("/api/svc/settings/tunnel_start", tunnelBody());
        const r = (res && res.result) || {};
        if (out) out.textContent = JSON.stringify(r, null, 2).slice(0, 4000);
        if (r.enable_url) authUrl = r.enable_url;
        notify(r.ok ? "Tunnel started." : (r.error || "Tunnel did not start."), r.ok ? "ok" : "error");
        await load();
      } else if (a === "tun-stop") {
        await post("/api/svc/settings/tunnel_stop", {});
        notify("Tunnel stopped.", "ok");
        if (out) out.textContent = "";
        await load();
      } else if (a === "refresh") {
        await load();
        notify("Tunnel status refreshed.", "ok");
      } else if (a === "rotate-token") {
        const ok = await askConfirm({ title: "Rotate the remote access token?", body: "Existing remote sessions using the old token will need the new one.", confirmLabel: "Rotate Token", cancelLabel: "Cancel", danger: true });
        if (!ok) return;
        await post("/api/svc/settings/remote_auth", { rotate_token: true });
        notify("Token rotated.", "ok");
        await load();
      } else if (a === "mod-add") {
        const res = await post("/api/svc/settings/mod_add", { harness: p });
        notify(`Installed SantaWork mod for ${(res.mod && res.mod.name) || p}.`, "ok");
      } else if (a === "mod-remove") {
        const ok = await askConfirm({
          title: `Remove SantaWork mod from “${p}”?`,
          body: "Removes only SantaWork's symlinks, hooks, and marker blocks while preserving your personal harness config.",
          confirmLabel: "Remove Mod",
          cancelLabel: "Cancel",
          danger: true,
        });
        if (!ok) return;
        const res = await post("/api/svc/settings/mod_remove", { harness: p });
        notify(`Removed SantaWork mod from ${(res.mod && res.mod.name) || p}.`, "ok");
      } else if (a === "save-mesh-sync") {
        await post("/api/svc/settings/mesh_sync", vals(root.querySelector("#st-mesh-sync")));
        notify("Saved Network Config Sync settings.", "ok");
      } else if (a === "mesh-sync-now") {
        const res = await post("/api/svc/settings/mesh_sync_now", {});
        const r = (res && res.result) || {};
        const bad = r.ok === false || r.status === "error" || r.error;
        const peerCount = r.synced_nodes ?? r.peers;
        notify(bad ? `Network sync failed: ${r.error || r.message || "unknown error"}`
          : `Network sync done${r.message ? `: ${r.message}` : ""}${peerCount != null ? ` (${peerCount} peer(s))` : ""}.`, bad ? "error" : "ok");
      } else if (a === "cli-models-sync") {
        const res = await post("/api/svc/settings/cli_models_sync", { targets: ["pi", "maki"] });
        const t = (res && res.targets) || {};
        const n = (k) => (t[k] && t[k].models_count) ?? 0;
        notify(`Configured Pi (${n("pi")} models) & Maki (${n("maki")} models).`, "ok");
      } else if (a === "jev-save") {
        const body = {
          provider: root.querySelector("#st-jev-preset").value,
          endpoint: root.querySelector("#st-jev-endpoint").value.trim(),
          model: root.querySelector("#st-jev-model").value.trim(),
        };
        const key = root.querySelector("#st-jev-key").value.trim();
        if (key) body.api_key = key;
        await post("/api/svc/settings/jev", body);
        notify("Saved Jev config.", "ok");
        await load();
      } else if (a === "jev-test") {
        const res = await post("/api/svc/settings/jev_test", {});
        const r = (res && res.result) || {};
        if (jevOut) jevOut.textContent = JSON.stringify(r, null, 2).slice(0, 4000);
        notify(r.ok ? `Jev answered “${r.choice}” in ${r.latency_ms} ms.` : (r.error || "Jev test failed."), r.ok ? "ok" : "error");
      } else if (a === "save-watch") {
        await post("/api/svc/settings/codeindex_watcher", vals(root.querySelector("#st-watch")));
        notify("Saved Code Index Watcher settings.", "ok");
      } else if (a === "save-reorg") {
        await post("/api/svc/settings/memory_reorganize", vals(root.querySelector("#st-reorg")));
        notify("Saved Memory Reorganize schedule.", "ok");
      } else if (a === "sync") {
        await post("/api/svc/codeindex/watch_sync", { project_id: p });
        notify(`Queued async sync for “${p}”.`, "ok");
      } else if (a === "remove") {
        const ok = await askConfirm({
          title: `Stop watching “${p}”?`,
          body: "The folder will no longer be auto-synced. Its existing index remains until deleted.",
          confirmLabel: "Stop watching",
          cancelLabel: "Keep",
          danger: true,
        });
        if (!ok) return;
        await post("/api/svc/codeindex/watch_remove", { project_id: p });
        notify(`Removed watched folder “${p}”.`, "ok");
      } else if (a === "preview" || a === "apply") {
        if (a === "apply") {
          const ok = await askConfirm({
            title: "Reorganize memories now?",
            body: "A full snapshot is saved first so you can restore it at any time.",
            confirmLabel: "Reorganize Now",
            cancelLabel: "Cancel",
            danger: true,
          });
          if (!ok) return;
        }
        const v = vals(root.querySelector("#st-reorg"));
        const res = await post("/api/svc/memory/reorganize", { apply: a === "apply", similarity_threshold: v.similarity_threshold });
        const outEl = root.querySelector("#st-reorg .st-out");
        if (outEl) outEl.textContent = JSON.stringify(res.result || res, null, 2).slice(0, 6000);
        notify(a === "apply" ? "Memory reorganization completed." : "Dry-run preview ready.", "ok");
      } else if (a === "restore") {
        const ok = await askConfirm({
          title: `Restore snapshot “${p}”?`,
          body: "Restores worker memories from this pre-reorganization snapshot.",
          confirmLabel: "Restore Snapshot",
          cancelLabel: "Cancel",
          danger: true,
        });
        if (!ok) return;
        await post("/api/svc/memory/reorganize_restore", { run_id: p, apply: true });
        notify(`Restored snapshot “${p}”.`, "ok");
      }
      if (a !== "preview" && a !== "jev-test" && !a.startsWith("copy-")) await load();
    } catch (err) {
      const msg = String((err && err.message) || err);
      if (out) out.textContent = msg;
      notify(msg, "error");
    } finally {
      b.disabled = false;
    }
  }

  function change(e) {
    if (!root) return;
    if (e.target.dataset && e.target.dataset.k === "enabled" && e.target.closest("#st-mesh-sync")) {
      syncDim();
    } else if (e.target.id === "st-lang-sel") {
      const box = root.querySelector(".st-custom");
      if (box) box.classList.toggle("st-hidden", e.target.value !== "__custom__");
    } else if (e.target.id === "st-jev-preset") {
      const v = e.target.value;
      const ep = root.querySelector("#st-jev-endpoint"), md = root.querySelector("#st-jev-model");
      const presets = {
        opencode: ["https://opencode.ai/zen/v1/systemone", "jev-1.13-free"],
        gemini: ["https://generativelanguage.googleapis.com/v1beta/decisions", "gemini-decision-2"],
        typesafe: ["https://api.typesafe.ai/v1/systemone", "jev-latest"],
        vercel: ["https://ai-gateway.vercel.sh/typesafe/v1/systemone", "typesafe-ai/jev"],
      };
      if (presets[v]) { ep.value = presets[v][0]; md.value = presets[v][1]; }
    }
  }

  async function submit(e) {
    if (!e.target.matches("form[data-form=add]")) return;
    e.preventDefault();
    const f = new FormData(e.target);
    try {
      await post("/api/svc/codeindex/watch_add", { path: f.get("path"), project_id: f.get("project_id") || undefined });
      notify("Added watched folder (indexing in background).", "ok");
      await load();
    } catch (err) {
      notify(String((err && err.message) || err), "error");
    }
  }

  async function load() {
    if (!root) return;
    try {
      const data = await V2.api.get(API);
      if (!root) return;
      render(data);
      ctxRef?.setFreshness?.(Date.now() / 1000);
    } catch (err) {
      if (!root) return;
      root.textContent = "";
      V2.ui.error(root, {
        what: "Couldn't load Settings",
        why: String((err && err.message) || err),
        onRetry: () => load(),
      });
    }
  }

  V2.register({
    id: "settings",
    title: "Settings",
    group: "Settings",
    keys: "t",
    purpose: "Mod Connect URLs, response language, Network Config Sync, remote access & auto-tunnel, Jev decision model, Supported Harness Mods, Code Index Watcher folders and Memory Reorganize schedule.",
    mount(el, ctx) {
      root = el;
      ctxRef = ctx || null;
      el.addEventListener("click", act);
      el.addEventListener("change", change);
      el.addEventListener("submit", submit);
      load();
    },
    unmount() {
      root = null;
      ctxRef = null;
    },
  });
})();

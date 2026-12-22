(() => {
  "use strict";

  const formats = {
    "auto": "Auto (9router: Anthropic + OpenAI Responses)",
    "openai-completions": "OpenAI Chat Completions",
    "openai-responses": "OpenAI Responses",
    "anthropic-messages": "Anthropic Messages",
  };
  const API = "/api/providers";
  let mountSeq = 0;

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

  function mount(root, ctx) {
    const seq = ++mountSeq;
    const alive = () => seq === mountSeq;

    const list = el("div", { class: "t-provider-list" });
    const form = el("form", { class: "t-provider-form" });
    const fields = el("fieldset", { class: "t-provider-fields" });
    const status = el("p", { class: "caption", role: "status" });
    const title = el("legend", { text: "New provider" });
    const id = el("input", { required: "", pattern: "[a-z0-9][a-z0-9_\\-]{0,39}", placeholder: "e.g. a, openrouter, deepseek, vllm", autocomplete: "off" });
    const name = el("input", { required: "", placeholder: "Display name" });
    const enabled = el("input", { type: "checkbox" });
    const format = el("select", {}, ...Object.entries(formats).map(([value, text]) => el("option", { value, text })));
    const base = el("input", { type: "url", required: "", placeholder: "https://api.example.com/v1" });
    const key = el("input", { type: "password", autocomplete: "new-password" });
    const clearKey = el("input", { type: "checkbox" });
    const mappings = el("div", { class: "t-provider-mappings" });
    const proxyInfo = el("small", { class: "caption" });
    const modelList = el("ul", { class: "t-provider-models" });
    const filter = el("input", { type: "search", placeholder: "Filter model IDs", oninput: () => renderModels() });
    const manual = el("input", { placeholder: "e.g. vendor/model", autocomplete: "off" });

    const label = (text, input) => el("label", {}, el("span", { text }), input);
    const check = (text, input) => el("label", { class: "t-provider-check" }, input, text);
    const button = (text, cls, onclick) => el("button", { type: "button", class: cls || "btn", text, onclick });

    let current = null;
    let items = [], proxies = null, models = [], connectedHarnesses = [];
    let ignored = new Set(), proxyIds = new Set();
    const HARNESS_NAMES = { pi: "Pi", maki: "Maki" };
    const invalidate = () => window.V2?.invalidateModelCatalog?.();
    const save = el("button", { type: "submit", class: "btn primary", text: "Save provider" });
    const test = button("Test connection", "btn", () => probe("test"));
    const discover = button("Refresh Model List", "btn", () => probe("discover-models"));
    const addModel = button("Add model ID", "btn sm", () => {
      const model = manual.value.trim();
      if (!model || /[\x00-\x1f\x7f]/.test(model)) {
        manual.setCustomValidity("Enter a valid model ID.");
        manual.reportValidity();
        return;
      }
      if (!models.includes(model)) models.push(model);
      manual.value = "";
      renderModels();
      manual.focus();
    });
    manual.addEventListener("input", () => manual.setCustomValidity(""));
    manual.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.isComposing) return;
      event.preventDefault();
      addModel.click();
    });
    const remove = button("Delete provider", "btn danger", async () => {
      if (!current) return;
      const targetId = current.id;
      run(async () => {
        if (!await ctx.confirm({
          title: `Delete provider “${targetId}”?`,
          body: "Removes this provider and its stored API key and legacy proxy credentials.",
          confirmLabel: "Delete provider",
          cancelLabel: "Keep",
          danger: true,
        }) || !alive()) return;
        await V2.api.post(API + "/delete", { id: targetId });
        invalidate();
        if (!alive()) return;
        items = items.filter((p) => p.id !== targetId);
        reset(null);
        status.textContent = "Provider deleted.";
        ctx.toast(`Deleted provider “${targetId}”.`, { kind: "ok" });
      });
    });
    const add = button("+ New provider", "btn", () => { reset(null); id.focus(); });

    const enableAllBtn = button("Enable All", "btn sm", () => setIgnored({ ignored_models: [] }, enableAllBtn));
    const ignoreAllBtn = button("Ignore All", "btn sm", () => setIgnored({ ignored_models: [...new Set([...ignored, ...models])] }, ignoreAllBtn));

    fields.append(
      title,
      label("Provider ID (lowercase slug)", id),
      label("Name", name),
      label("API format", format),
      label("Base URL", base),
      label("API key", key),
      check("Remove stored API key", clearKey),
      check("Enabled", enabled),
      el("fieldset", { class: "t-provider-section" },
        el("legend", { text: "Mapped Proxies (from Proxy Pool)" }),
        proxyInfo, mappings,
        el("a", { class: "btn sm ghost", href: "#/proxies", text: "Manage Proxy Pool →" })),
      el("fieldset", { class: "t-provider-section" },
        el("legend", { text: "Models & Pool Visibility (Ignore Filter)" }),
        label("Search models", filter),
        label("Manual model ID", manual),
        el("div", { class: "t-provider-actions" }, addModel, enableAllBtn, ignoreAllBtn),
        modelList),
      el("div", { class: "t-provider-actions" }, save, test, discover, remove)
    );
    form.append(fields);
    root.replaceChildren(el("div", { class: "t-providers" }, list, add, form, status));

    function reset(p = null) {
      current = p;
      title.textContent = p ? `Edit ${p.name || p.id}` : "New provider";
      id.value = p?.id || "";
      id.readOnly = Boolean(p);
      name.value = p?.name || "";
      format.value = p?.api_format || "openai-completions";
      enabled.checked = p?.enabled ?? true;
      base.value = p?.base_url || "";
      key.value = "";
      key.placeholder = p?.has_api_key ? `${p.api_key_masked} (kept if blank)` : "Optional (stored in ~/.santawork/provider-secrets.json)";
      clearKey.checked = false;
      clearKey.disabled = !p?.has_api_key;
      proxyIds = new Set(p?.proxy_ids || []);
      models = [...(p?.models || [])];
      ignored = new Set(p?.ignored_models || []);
      filter.value = manual.value = "";
      manual.setCustomValidity("");
      test.disabled = discover.disabled = remove.disabled = !p;
      status.textContent = "";
      renderMappings();
      renderModels();
      renderProviders();
    }

    function renderMappings() {
      proxyInfo.textContent = proxies === null ? "Proxy Pool unavailable; existing mappings are kept."
        : (current?.proxy?.enabled
          ? "The existing legacy proxy is used if no mapped proxy applies."
          : "Direct connection when none selected.");
      const order = el("span", { class: "caption", text: [...proxyIds].join(" → ") || "None" });
      mappings.replaceChildren(...(proxies || []).map((p) => {
        const input = el("input", { type: "checkbox", onchange: () => {
          if (input.checked) proxyIds.add(p.id);
          else proxyIds.delete(p.id);
          order.textContent = [...proxyIds].join(" → ") || "None";
        } });
        input.checked = proxyIds.has(p.id);
        return check(`${p.name} (${p.id}) · ${p.url} · ${p.enabled ? "Enabled" : "Disabled"}`, input);
      }));
      if (proxies?.length) mappings.append(el("p", { class: "caption" }, "Failover order: ", order));
    }


    function renderModels(focusModel) {
      const query = filter.value.trim().toLowerCase();
      const poolUsage = current?.pool_usage || {};
      let focus;
      const rows = models.filter((model) => model.toLowerCase().includes(query)).map((model) => {
        const hidden = ignored.has(model);
        const usedIn = Array.isArray(poolUsage[model]) ? poolUsage[model] : [];
        const toggle = button(hidden ? "Include" : "Ignore", "btn sm", () => setIgnored({ model, ignored: !hidden }, toggle));
        toggle.setAttribute("aria-label", `${toggle.textContent} ${model}`);
        if (model === focusModel) focus = toggle;
        const removeModel = button("×", "btn sm danger", () => {
          models = models.filter((m) => m !== model);
          renderModels();
          filter.focus();
        });
        removeModel.setAttribute("aria-label", `Remove ${model} on save`);
        const poolChip = (!hidden && usedIn.length) ? el("span", {
          class: "chip",
          title: usedIn.join(", "),
          text: usedIn.length === 1 ? `In ${usedIn[0]}` : `In ${usedIn.length} pools`,
        }) : null;
        return el("li", {}, el("code", { text: model }),
          el("span", { class: "chip", text: hidden ? "Ignored (hidden from Pools)" : "Active in Pools" }),
          poolChip,
          toggle, removeModel);
      });
      modelList.replaceChildren(...(rows.length ? rows : [el("li", { class: "caption", text: "No matching models." })]));
      return focus;
    }

    function buildIgnoreConfirm(targetModels, removedFromPools, providerLabel) {
      const poolLabels = [...new Set((removedFromPools || []).map((r) => r.label))];
      const emptiedLabels = [...new Set((removedFromPools || []).filter((r) => r.emptied).map((r) => r.label))];
      const fastEmptied = (removedFromPools || []).some((r) => r.pool === "fast" && r.emptied);
      const emptyWarn = emptiedLabels.length
        ? `\n\nWarning: ${emptiedLabels.join(", ")} will become empty${fastEmptied ? " (Fast mode will be turned off until another model is added)" : ""}.`
        : "";
      if (targetModels.length === 1) {
        const model = targetModels[0];
        if (poolLabels.length > 0) {
          return {
            title: `Ignore “${model}” and remove from ${poolLabels.length === 1 ? "1 pool" : `${poolLabels.length} pools`}?`,
            body: `Ignoring “${model}” hides it from Pools & WebChat and automatically removes it from:\n• ${poolLabels.join("\n• ")}${emptyWarn}`,
            confirmLabel: "Ignore & remove from pools",
            cancelLabel: "Cancel",
            danger: true,
          };
        }
        return {
          title: `Ignore “${model}”?`,
          body: `Ignoring “${model}” hides it from Pools & WebChat, and automatically removes it from any pool if assigned (currently not in any pool).`,
          confirmLabel: "Ignore model",
          cancelLabel: "Cancel",
          danger: true,
        };
      }
      const count = targetModels.length;
      const affectedModels = [...new Set((removedFromPools || []).map((r) => r.model))];
      const preview = affectedModels.slice(0, 5).join(", ") + (affectedModels.length > 5 ? ` (+${affectedModels.length - 5} more)` : "");
      if (poolLabels.length > 0) {
        return {
          title: count > 0
            ? `Ignore ${count} models and remove from ${poolLabels.length === 1 ? "1 pool" : `${poolLabels.length} pools`}?`
            : `Remove ignored models from ${poolLabels.length === 1 ? "1 pool" : `${poolLabels.length} pools`}?`,
          body: (count > 0
            ? `Ignoring ${count} models on “${providerLabel}” hides them from Pools & WebChat and automatically removes ${affectedModels.length === 1 ? `“${affectedModels[0]}”` : `${affectedModels.length} models (${preview})`} from:\n• ${poolLabels.join("\n• ")}`
            : `Removes already-ignored ${affectedModels.length === 1 ? `model “${affectedModels[0]}”` : `models (${preview})`} from:\n• ${poolLabels.join("\n• ")}`) + emptyWarn,
          confirmLabel: count > 0 ? "Ignore all & remove from pools" : "Remove from pools",
          cancelLabel: "Cancel",
          danger: true,
        };
      }
      return {
        title: `Ignore ${count} models on “${providerLabel}”?`,
        body: `Ignoring these ${count} models hides them from Pools & WebChat, and automatically removes them from any pool if assigned (none currently in pools).`,
        confirmLabel: "Ignore all models",
        cancelLabel: "Cancel",
        danger: true,
      };
    }

    async function setIgnored(change, triggerEl) {
      const localNew = "ignored_models" in change
        ? change.ignored_models.filter((m) => !ignored.has(m))
        : (change.ignored ? (ignored.has(change.model) ? [] : [change.model]) : []);
      const wantsIgnore = "ignored_models" in change
        ? (change.ignored_models.length > 0 && (localNew.length > 0 || Boolean(current)))
        : Boolean(change.ignored);

      let cancelled = false;
      if (current) {
        await run(async () => {
          let targetModels = localNew;
          let removedPreview = [];
          if (wantsIgnore) {
            const preview = await V2.api.post(API + "/set-ignored", { id: current.id, ...change, dry_run: true });
            if (!alive()) return;
            targetModels = Array.isArray(preview.newly_ignored) ? preview.newly_ignored : localNew;
            removedPreview = Array.isArray(preview.removed_from_pools) ? preview.removed_from_pools : [];
            if ("ignored_models" in change && !targetModels.length && !removedPreview.length) {
              status.textContent = "All listed models are already ignored.";
              return;
            }
            const provLabel = current.name ? `${current.name} (${current.id})` : current.id;
            if (!await ctx.confirm(buildIgnoreConfirm(targetModels.length ? targetModels : (change.model ? [change.model] : []), removedPreview, provLabel)) || !alive()) {
              cancelled = true;
              return;
            }
          }
          const resp = await V2.api.post(API + "/set-ignored", { id: current.id, ...change });
          const { provider } = resp;
          const droppedIds = [...new Set([...(resp.newly_ignored || []), ...((resp.removed_from_pools || []).map((r) => r.model))])];
          if (droppedIds.length) window.V2?.onProviderModelsIgnored?.(current.id, droppedIds, resp);
          invalidate();
          if (!alive()) return;
          updateProvider(provider);
          ignored = new Set(provider.ignored_models);
          const removedPools = [...new Set((resp.removed_from_pools || []).map((r) => r.label))];
          if (removedPools.length) {
            const msg = targetModels.length === 1
              ? `Ignored “${targetModels[0]}” and removed from ${removedPools.join(", ")}.`
              : `Model visibility saved · removed from ${removedPools.join(", ")}.`;
            status.textContent = msg;
            ctx?.toast?.(msg, { kind: "ok" });
          } else {
            status.textContent = "Model visibility saved.";
          }
        });
      } else {
        if (wantsIgnore) {
          if ("ignored_models" in change && !localNew.length) {
            status.textContent = "All listed models are already ignored.";
            return;
          }
          const draftLabel = name.value.trim() || id.value.trim() || "new provider";
          if (!await ctx.confirm(buildIgnoreConfirm(localNew.length ? localNew : (change.model ? [change.model] : []), [], draftLabel)) || !alive()) {
            triggerEl?.focus?.();
            return;
          }
        }
        if (change.ignored_models) ignored = new Set(change.ignored_models);
        else if (change.ignored) ignored.add(change.model);
        else ignored.delete(change.model);
      }
      if (alive()) {
        const focusTarget = renderModels(change.model);
        if (focusTarget) focusTarget.focus();
        else if (cancelled || "ignored_models" in change) triggerEl?.focus?.();
      }
    }

    function renderProviders() {
      list.replaceChildren(...items.map((p) => button(
        `${p.name} (${p.id}) · ${(p.active_models || p.models || []).length} active models · ${p.enabled ? "Enabled" : "Disabled"}`,
        current?.id === p.id ? "btn primary" : "btn",
        () => { reset(p); name.focus(); }
      )));
    }

    function updateProvider(provider) {
      items = items.some((p) => p.id === provider.id)
        ? items.map((p) => p.id === provider.id ? provider : p) : [...items, provider];
      current = provider;
      renderProviders();
      ctx.setFreshness?.(Date.now() / 1000);
    }

    async function run(fn) {
      status.textContent = "";
      list.inert = fields.disabled = add.disabled = true;
      try {
        await fn();
      } catch (err) {
        if (!alive()) return;
        const msg = (err && err.message) || String(err);
        status.textContent = msg;
        ctx?.toast?.(msg, { kind: "error" });
      } finally {
        if (alive()) list.inert = fields.disabled = add.disabled = false;
      }
    }

    async function promptHarnessSync() {
      const targets = connectedHarnesses.filter((h) => h === "pi" || h === "maki");
      const hasActive = items.some((p) => p.enabled !== false && (p.active_models || []).length > 0);
      if (!targets.length || !hasActive) return;
      const names = targets.map((h) => HARNESS_NAMES[h] || h).join(" & ");
      const ok = await ctx.confirm({
        title: `Update connected backend harness${targets.length > 1 ? "es" : ""} (${names})?`,
        body: `Sync all active Custom Provider models (excluding all ignored models) to ${names}?`,
        confirmLabel: "OK",
        cancelLabel: "Skip",
      });
      if (!ok || !alive()) return;
      const syncRes = await V2.api.post("/api/cli-models/sync", { targets });
      if (!alive()) return;
      const synced = (syncRes && syncRes.targets) || {};
      const detail = targets.map((cli) => `${HARNESS_NAMES[cli] || cli} (${(synced[cli] && synced[cli].models_count) || 0} models)`).join(" & ");
      status.textContent = status.textContent ? `${status.textContent} · synced ${detail}` : `Synced ${detail}.`;
      ctx?.toast?.(`Updated ${detail}.`, { kind: "ok" });
    }

    function probe(action) {
      if (!current) return;
      const refresh = action === "discover-models";
      run(async () => {
        if (refresh && JSON.stringify(models) !== JSON.stringify(current.models) && !await ctx.confirm({
          title: "Replace unsaved model edits?",
          body: "Refreshing replaces the model list with models discovered from the saved provider connection.",
          confirmLabel: "Refresh Model List",
        })) return;
        if (!alive()) return;
        const result = await V2.api.post(API + "/" + action, refresh ? { id: current.id, save: true } : { id: current.id });
        if (Array.isArray(result.connected_harnesses)) connectedHarnesses = result.connected_harnesses;
        if (result.ok && refresh) {
          const droppedIds = [...new Set([...(result.vanished_models || []), ...((result.removed_from_pools || []).map((r) => r.model))])];
          if (droppedIds.length) window.V2?.onProviderModelsIgnored?.(current.id, droppedIds, result);
          invalidate();
        }
        if (!alive()) return;
        const found = result.models || [];
        if (result.ok && refresh) {
          const provider = result.provider;
          updateProvider(provider);
          models = [...provider.models];
          ignored = new Set(provider.ignored_models || []);
          renderModels();
        }
        const removedPools = [...new Set((result.removed_from_pools || []).map((r) => r.label))];
        const removedNote = (refresh && removedPools.length) ? ` · removed missing models from ${removedPools.join(", ")}` : "";
        const summary = `${result.ok ? "Connected" : "Connection / discovery failed"} · HTTP ${result.http_status ?? "—"} · ${result.latency_ms ?? "—"} ms · ${found.length} models · ${result.proxy_used ? "via proxy" : "direct"}${removedNote}`;
        status.textContent = summary;
        ctx?.toast?.(summary, { kind: result.ok ? "ok" : "error" });
        if (result.ok && refresh) await promptHarnessSync();
      });
    }

    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const body = {
        id: id.value.trim(),
        name: name.value.trim(),
        enabled: enabled.checked,
        base_url: base.value.trim(),
        api_format: format.value,
        models,
        ignored_models: [...ignored],
      };
      if (proxies !== null) body.proxy_ids = [...proxyIds];
      if (clearKey.checked || key.value) body.api_key = clearKey.checked ? "" : key.value;
      run(async () => {
        if (body.ignored_models.length) {
          const prevSet = new Set(current?.ignored_models || []);
          const newly = body.ignored_models.filter((m) => !prevSet.has(m));
          const preview = await V2.api.post(API + "/save", { ...body, dry_run: true });
          if (!alive()) return;
          const removedPreview = Array.isArray(preview.removed_from_pools) ? preview.removed_from_pools : [];
          if ((current && newly.length) || removedPreview.length) {
            const provLabel = body.name ? `${body.name} (${body.id})` : body.id;
            if (!await ctx.confirm(buildIgnoreConfirm(newly, removedPreview, provLabel)) || !alive()) return;
          }
        }
        const result = await V2.api.post(API + "/save", body);
        if (Array.isArray(result.connected_harnesses)) connectedHarnesses = result.connected_harnesses;
        const droppedIds = [...new Set([...(result.newly_ignored || []), ...(result.vanished_models || []), ...((result.removed_from_pools || []).map((r) => r.model))])];
        if (droppedIds.length) window.V2?.onProviderModelsIgnored?.(body.id, droppedIds, result);
        invalidate();
        if (!alive()) return;
        updateProvider(result.provider);
        reset(result.provider);
        const removedPools = [...new Set((result.removed_from_pools || []).map((r) => r.label))];
        status.textContent = removedPools.length
          ? `Provider saved · removed models from ${removedPools.join(", ")}.`
          : "Provider saved.";
        ctx?.toast?.(removedPools.length
          ? `Saved provider “${body.id}” and removed models from ${removedPools.join(", ")}.`
          : `Saved provider “${body.id}”.`, { kind: "ok" });
        await promptHarnessSync();
      });
    });

    reset(null);
    run(async () => {
      const [providers, pool] = await Promise.all([V2.api.get(API), V2.api.get("/api/proxies").catch(() => null)]);
      if (!alive()) return;
      items = providers.providers || [];
      connectedHarnesses = Array.isArray(providers.connected_harnesses) ? providers.connected_harnesses : [];
      proxies = pool?.proxies ?? null;
      renderProviders();
      renderMappings();
      if (items.length === 1) reset(items[0]);
      ctx.setFreshness?.(Date.now() / 1000);
    });
  }

  function unmount() {
    mountSeq += 1;
  }

  V2.register({
    id: "providers",
    title: "Custom Providers",
    group: "Models",
    keys: "v",
    purpose: "Manage upstream APIs, mapped proxies, and model visibility in Pools.",
    mount,
    unmount,
  });
})();

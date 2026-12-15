(() => {
  "use strict";

  const formats = {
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
    const id = el("input", { required: "", pattern: "[a-z0-9][a-z0-9_\\-]{0,39}", placeholder: "e.g. openrouter, deepseek, vllm", autocomplete: "off" });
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
    let items = [], proxies = null, models = [];
    let ignored = new Set(), proxyIds = new Set();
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
        el("div", { class: "t-provider-actions" }, addModel,
          button("Enable All", "btn sm", () => setIgnored({ ignored_models: [] })),
          button("Ignore All", "btn sm", () => setIgnored({ ignored_models: [...new Set([...ignored, ...models])] }))),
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
      let focus;
      const rows = models.filter((model) => model.toLowerCase().includes(query)).map((model) => {
        const hidden = ignored.has(model);
        const toggle = button(hidden ? "Include" : "Ignore", "btn sm", () => setIgnored({ model, ignored: !hidden }));
        toggle.setAttribute("aria-label", `${toggle.textContent} ${model}`);
        if (model === focusModel) focus = toggle;
        const removeModel = button("×", "btn sm danger", () => {
          models = models.filter((m) => m !== model);
          renderModels();
          filter.focus();
        });
        removeModel.setAttribute("aria-label", `Remove ${model} on save`);
        return el("li", {}, el("code", { text: model }),
          el("span", { class: "chip", text: hidden ? "Ignored (hidden from Pools)" : "Active in Pools" }),
          toggle, removeModel);
      });
      modelList.replaceChildren(...(rows.length ? rows : [el("li", { class: "caption", text: "No matching models." })]));
      return focus;
    }

    async function setIgnored(change) {
      if (current) {
        await run(async () => {
          const { provider } = await V2.api.post(API + "/set-ignored", { id: current.id, ...change });
          invalidate();
          if (!alive()) return;
          updateProvider(provider);
          ignored = new Set(provider.ignored_models);
          status.textContent = "Model visibility saved.";
        });
      } else if (change.ignored_models) {
        ignored = new Set(change.ignored_models);
      } else if (change.ignored) {
        ignored.add(change.model);
      } else {
        ignored.delete(change.model);
      }
      if (alive()) renderModels(change.model)?.focus();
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
        if (result.ok && refresh) invalidate();
        if (!alive()) return;
        const found = result.models || [];
        if (result.ok && refresh) {
          const provider = result.provider;
          updateProvider(provider);
          models = [...provider.models];
          ignored = new Set(provider.ignored_models || []);
          renderModels();
        }
        const summary = `${result.ok ? "Connected" : "Connection / discovery failed"} · HTTP ${result.http_status ?? "—"} · ${result.latency_ms ?? "—"} ms · ${found.length} models · ${result.proxy_used ? "via proxy" : "direct"}`;
        status.textContent = summary;
        ctx?.toast?.(summary, { kind: result.ok ? "ok" : "error" });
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
        const result = await V2.api.post(API + "/save", body);
        invalidate();
        if (!alive()) return;
        updateProvider(result.provider);
        reset(result.provider);
        status.textContent = "Provider saved.";
        ctx?.toast?.(`Saved provider “${body.id}”.`, { kind: "ok" });
      });
    });

    reset(null);
    run(async () => {
      const [providers, pool] = await Promise.all([V2.api.get(API), V2.api.get("/api/proxies").catch(() => null)]);
      if (!alive()) return;
      items = providers.providers || [];
      proxies = pool?.proxies ?? null;
      renderProviders();
      renderMappings();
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

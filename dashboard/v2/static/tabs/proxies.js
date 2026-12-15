(() => {
  "use strict";

  const API = "/api/proxies";
  let mountSeq = 0;

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (key === "text") node.textContent = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value);
    }
    node.append(...children);
    return node;
  }

  function mount(root, ctx) {
    const seq = ++mountSeq;
    const alive = () => seq === mountSeq;
    let items = [], current = null;
    const list = el("div", { class: "t-proxy-list" });
    const status = el("p", { class: "caption", role: "status" });
    const form = el("form");
    const fields = el("fieldset");
    const title = el("legend");
    const id = el("input", { required: "", pattern: "[a-z0-9][a-z0-9_\\-]{0,39}", autocomplete: "off" });
    const name = el("input", { required: "" });
    const enabled = el("input", { type: "checkbox" });
    const url = el("input", { type: "password", required: "", autocomplete: "new-password", spellcheck: "false",
      placeholder: "socks5://user:pass@host:port" });
    const clear = el("input", { type: "checkbox" });
    const noProxy = el("input", { placeholder: "localhost, .internal, 10.0.0.0/8" });
    const hint = el("p", { class: "caption" });
    const label = (text, input) => el("label", {}, text, input);
    const check = (text, input) => el("label", { class: "t-proxy-check" }, input, text);
    const button = (text, cls, onclick) => el("button", { type: "button", class: cls, text, onclick });
    const add = button("+ New Proxy", "btn", () => { reset(null); id.focus(); });
    const test = button("Test Proxy", "btn", () => run(async () => {
      const result = await V2.api.post(API + "/test", { id: current.id });
      if (!alive()) return;
      report(`${result.ok ? "Proxy test passed" : result.error || "Proxy test failed"} · HTTP ${result.http_status ?? "—"} · ${result.latency_ms} ms`,
        result.ok ? "ok" : "error");
    }));
    const remove = button("Delete Proxy", "btn danger", () => run(async () => {
      const target = current.id;
      if (!await ctx.confirm({ title: `Delete proxy “${target}”?`, body: "Removes its credentials and unmaps it from all providers.",
        confirmLabel: "Delete Proxy", cancelLabel: "Keep", danger: true }) || !alive()) return;
      await V2.api.post(API + "/delete", { id: target });
      if (!alive()) return;
      items = items.filter((p) => p.id !== target);
      reset(null);
      add.focus();
      report("Proxy deleted.", "ok");
    }));
    fields.append(title, label("Proxy ID", id), label("Display Name", name), check("Enabled", enabled),
      label("Proxy URL (http://, https://, socks5://user:pass@host:port)", url),
      check("Remove stored credentials", clear), label("No-proxy bypass hosts / CIDR", noProxy),
      el("div", { class: "t-proxy-actions" }, el("button", { type: "submit", class: "btn primary", text: "Save Proxy" }), test, remove), hint);
    form.append(fields);
    root.replaceChildren(el("div", { class: "t-proxies" }, list, add, form, status));

    function reset(proxy) {
      current = proxy;
      title.textContent = proxy ? `Edit ${proxy.name}` : "New proxy";
      id.value = proxy?.id || "";
      id.readOnly = Boolean(proxy);
      name.value = proxy?.name || "";
      enabled.checked = proxy?.enabled ?? true;
      url.value = proxy?.url || "";
      noProxy.value = proxy?.no_proxy || "";
      clear.checked = false;
      clear.disabled = !proxy?.has_credentials;
      test.disabled = remove.disabled = !proxy;
      hint.textContent = proxy ? "Test Proxy uses the saved settings. Credentials are kept when the URL is unchanged." : "Save before testing.";
      status.textContent = "";
      list.replaceChildren(...items.map((p) => {
        const btn = button(`${p.name} (${p.id})`, current?.id === p.id ? "btn primary" : "btn", () => { reset(p); name.focus(); });
        btn.append(el("span", { class: "chip", text: p.enabled ? "Enabled" : "Disabled" }),
          el("code", { text: p.url }), el("span", { class: "caption", text: p.has_credentials ? "Credentials stored" : "No credentials" }));
        return btn;
      }));
      if (!items.length) list.append(el("p", { class: "caption", text: "No proxies configured." }));
    }

    function report(message, kind) {
      status.textContent = message;
      ctx.toast(message, { kind });
    }

    async function run(fn) {
      status.textContent = "";
      fields.disabled = add.disabled = list.inert = true;
      try {
        await fn();
      } catch (err) {
        if (alive()) report(err.message, "error");
      } finally {
        if (alive()) fields.disabled = add.disabled = list.inert = false;
      }
    }

    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const body = { id: id.value.trim(), name: name.value.trim(), enabled: enabled.checked,
        url: url.value.trim(), no_proxy: noProxy.value.trim(), clear_credentials: clear.checked };
      if (!current && items.some((proxy) => proxy.id === body.id)) {
        report("That proxy ID is already in use. Select the existing proxy to edit it.", "error");
        id.focus();
        return;
      }
      run(async () => {
        const { proxy } = await V2.api.post(API + "/save", body);
        if (!alive()) return;
        items = current ? items.map((p) => p.id === proxy.id ? proxy : p) : [...items, proxy];
        reset(proxy);
        report("Proxy saved.", "ok");
      });
    });

    reset(null);
    run(async () => {
      const result = await V2.api.get(API);
      if (!alive()) return;
      items = result.proxies;
      reset(null);
      ctx.setFreshness?.(Date.now() / 1000);
    });
  }

  function unmount() {
    mountSeq += 1;
  }

  V2.register({ id: "proxies", title: "Proxy Pool", group: "Settings", keys: "y",
    purpose: "Manage shared HTTP, HTTPS, and SOCKS5 proxies mapped to Custom Providers.", mount, unmount });
})();

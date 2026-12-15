/* Tab type: analytical / admin-info (DESIGN.md §1). */
(() => {
  "use strict";
  const { api, ui, fmt } = window.V2;
  const endpoint = "/api/swarm/pipelines",
    limitKey = "santa.v2.pipelines.limit";
  const sizes = [10, 15, 25, 50];
  const labels = {
    all: "All",
    running: "Active",
    completed: "Completed",
    failed: "Failed",
    cancelled: "Cancelled",
  };
  const harness = {
    claude: "Claude",
    agy: "Antigravity",
    antigravity: "Antigravity",
    pi: "Pi",
    codex: "Codex",
    zcode: "ZCode",
  };
  const offset = () => -new Date().getTimezoneOffset();
  const pad = (n) => String(n).padStart(2, "0");
  const dayKey = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const localDate = (key) => new Date(key + "T12:00:00");
  const dateOK = (key) => /^\d{4}-\d\d-\d\d$/.test(key) && dayKey(localDate(key)) === key;
  const relativeDay = (key) => {
    const d = new Date();
    if (dayKey(d) === key) return "Today";
    d.setDate(d.getDate() - 1);
    return dayKey(d) === key ? "Yesterday" : "";
  };
  const timestamp = (s) => (Number(s) ? Number(s) / (Number(s) > 1e12 ? 1000 : 1) : Date.parse(s) / 1000);
  const num = (n) => fmt.num(n || 0);
  function h(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === "open" || k === "disabled") {
        node[k] = Boolean(v);
        if (v) node.setAttribute(k, "");
      } else if (v == null) continue;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v);
    }
    node.append(...children.filter((c) => c !== false && c != null));
    return node;
  }
  const row = (...c) => h("div", { class: "pl-row" }, ...c);
  const btn = (text, click, attrs = {}) =>
    h("button", { type: "button", class: "btn", "data-focus-key": text, onclick: click, ...attrs }, text);
  const chip = (text) => (text ? h("span", { class: "pl-chip" }, text) : null);
  const status = (s) =>
    ui.status(
      { completed: "ok", running: "running", active: "running", failed: "error", cancelled: "warn" }[s] || "idle",
      s || "Unknown",
    );
  const elapsed = (ms) => (ms == null ? null : fmt.dur(ms / 1000));
  const pid = (p) => p.pipelineId || p.id;
  function restore(host, key) {
    if (key)
      Array.from(host.querySelectorAll("[data-focus-key]"))
        .find((n) => n.dataset.focusKey === key)
        ?.focus({ preventScroll: true });
  }

  // Convert an unpaged archive to the same facets and page envelope as the daily API.
  function legacy(rows, s) {
    const days = new Map(),
      counts = {},
      matches = [];
    for (const p of rows) {
      const fields = [pid(p), p.name, p.repoRoot, ...(p.tasks || []).flatMap((t) => [t.id, t.title])];
      if (
        !fields.some((x) =>
          String(x || "")
            .toLowerCase()
            .includes(s.q.toLowerCase()),
        )
      )
        continue;
      const stamp = timestamp(p.createdAt || p.updatedAt || p.completedAt);
      const date = p.day || p.date || dayKey(Number.isFinite(stamp) ? new Date(stamp * 1000) : new Date());
      if (s.status === "all" || p.status === s.status) {
        const d = days.get(date) || { date, total: 0 };
        d.total++;
        d[p.status] = (d[p.status] || 0) + 1;
        days.set(date, d);
      }
      matches.push({ date, p });
    }
    const selected = s.date || [...days.keys()].sort().pop() || dayKey(new Date());
    const filtered = matches.filter(({ date, p }) => {
      if (selected !== "all" && date !== selected) return false;
      counts.all = (counts.all || 0) + 1;
      counts[p.status] = (counts[p.status] || 0) + 1;
      return s.status === "all" || p.status === s.status;
    });
    const total = filtered.length,
      page = Math.min(s.page, Math.max(1, Math.ceil(total / s.limit)));
    return {
      days: [...days.values()],
      selected_date: selected,
      status_counts: counts,
      total_all: rows.length,
      pagination: { page, total },
      pipelines: filtered.slice((page - 1) * s.limit, page * s.limit).map((x) => x.p),
    };
  }
  function normalize(data, s) {
    if (!Array.isArray(data.days)) data = legacy(data.pipelines || [], s);
    const days = data.days
      .map((d) => ({ ...d, ...d.status_counts, total: d.matched ?? d.matching ?? d.total ?? d.count ?? 0 }))
      .filter((d) => dateOK(d.date) && d.total > 0)
      .sort((a, b) => b.date.localeCompare(a.date));
    const selected = s.date || data.date || data.selected_date || days[0]?.date || dayKey(new Date());
    const pagination = data.pagination || {},
      rows = data.pipelines || [];
    return {
      days,
      selected,
      rows,
      counts: data.status_counts || {},
      page: pagination.page || s.page,
      total: pagination.total ?? data.total ?? rows.length,
      totalAll: data.total_all ?? rows.length,
    };
  }
  function card(p, i, open, deep, inspect) {
    const id = pid(p),
      tasks = p.tasks || [],
      counts = p.counts || {},
      ts = timestamp(p.completedAt || p.updatedAt || p.createdAt || p.timestamp);
    const relays = tasks.reduce((n, t) => n + (t.relay_count || 0), 0);
    const el = h(
      "details",
      {
        class: "pl-pipe-card",
        open: open.get(id) ?? (i === 0 || id === deep || ["running", "failed"].includes(p.status)),
      },
      h(
        "summary",
        { "data-focus-key": "pipe:" + id },
        status(p.status),
        h("strong", { class: "pl-name-trunc", title: p.name || "Pipeline", "data-full-name": p.name || "Pipeline" }, p.name || "Pipeline"),
        chip(id),
        chip(harness[p.launch_harness] || p.launch_harness),
        chip(p.repoRoot?.split(/[\\/]/).filter(Boolean).pop()),
        chip(p.after && "after: " + p.after),
        chip(p.resumedFrom && "resumed: " + p.resumedFrom),
        chip(`${counts.completed || 0}/${counts.total ?? tasks.length} done`),
        chip(counts.failed && counts.failed + " failed"),
        chip(relays && relays + " relays"),
        ts ? h("time", { title: fmt.abs(ts) }, fmt.rel(ts)) : null,
        chip(elapsed(p.duration_ms)),
      ),
    );
    el.addEventListener("toggle", () => {
      if (el.parentElement) open.set(id, el.open);
    });
    const seen = new Set();
    let pending = tasks,
      wave = 1;
    while (pending.length) {
      const ready = pending.filter((t) => (t.depends_on || []).every((d) => seen.has(d))),
        group = ready.length ? ready : pending;
      el.append(
        h(
          "h3",
          {},
          `${ready.length ? "Wave " + wave++ : "Unresolved dependencies"} · ${group.length} task${group.length === 1 ? "" : "s"}`,
        ),
      );
      for (const t of group) {
        const tries = t.attempt_count ?? t.attempts?.length ?? 0,
          jev = t.jev_meta || {};
        el.append(
          h(
            "article",
            { class: "pl-history-task" },
            row(
              status(t.status),
              h("strong", { class: "pl-name-trunc", title: t.title || t.id, "data-full-name": t.title || t.id }, t.title || t.id),
              chip(t.id),
              chip(t.cli && "CLI: " + t.cli),
              chip(t.model),
              chip(t.effort),
              chip(t.pinned_card),
              chip(Object.keys(jev).length && "Jev: " + (jev.jev_card || jev.jev_name || "routed")),
              ...(t.depends_on || []).map((d) => chip("← " + d)),
              chip(
                (tries || t.relay_count) &&
                  `${tries} attempt${tries === 1 ? "" : "s"} · ${t.relay_count || 0} relay${t.relay_count === 1 ? "" : "s"}`,
              ),
              chip(elapsed(t.duration_ms)),
              chip(t.headSha?.slice(0, 8)),
            ),
            (t.error || t.finalAnswerPreview) && h("p", {}, t.error || t.finalAnswerPreview),
            row(
              btn("Full log", () => inspect(p, t), {
                disabled: t.logExists === false,
                "data-focus-key": `log:${id}:${t.id}`,
              }),
            ),
          ),
        );
        seen.add(t.id);
      }
      if (!ready.length) break;
      pending = pending.filter((t) => !seen.has(t.id));
    }
    return el;
  }

  function logLine(item) {
    const e = item.event || item,
      kind = e.event_type || e.kind || "stdout";
    const group =
      /error|failure|stderr/i.test(kind) || /^\[ERR\]/.test(e.text || "")
        ? "Errors"
        : /tool/i.test(kind)
          ? "Tools"
          : kind === "thinking"
            ? "Thinking"
            : kind === "text"
              ? "Replies"
              : "Other";
    const text = [
      e.tool_name || e.tool,
      e.text ?? e.line,
      e.tool_input ?? e.input,
      e.tool_output ?? e.output ?? e.result,
      e.duration_ms != null ? fmt.dur(e.duration_ms / 1000) : null,
    ]
      .filter((x) => x != null)
      .map((x) => (typeof x === "string" ? x : JSON.stringify(x)))
      .join("\n");
    return { group, text: text || kind, key: e.id ?? [e.ts, kind, text].join(":") };
  }
  function openLog(p, t, ctx, onClose) {
    let seq = 0,
      closed = false,
      meta = {},
      entries = [],
      raw = [],
      category = "All",
      thinking = true,
      wrap = true,
      expanded = false,
      previews = "";
    const opened = new Map(),
      summary = h("section"),
      categories = row(),
      tools = row(),
      notice = h("div"),
      list = h("div", { class: "pl-stream" });
    const search = h("input", {
      type: "search",
      "aria-label": "Filter within log",
      placeholder: "Filter within log",
      oninput: render,
    });
    const filters = new Map();
    for (const name of ["All", "Thinking", "Tools", "Replies", "Errors", "Raw .log"]) {
      const b = btn(name, () => {
        category = name;
        render();
      });
      categories.append(b);
      filters.set(name, b);
    }
    function toggle(label, value, fn) {
      const b = btn("", () => {
        fn();
        sync();
        render();
      });
      function sync() {
        b.textContent = label + ": " + (value() ? "on" : "off");
        b.setAttribute("aria-pressed", value());
      }
      sync();
      return b;
    }
    const expand = btn("Expand all", () => {
      expanded = !expanded;
      opened.clear();
      expand.textContent = expanded ? "Collapse all" : "Expand all";
      render();
    });
    tools.append(
      search,
      toggle(
        "Thinking",
        () => thinking,
        () => {
          thinking = !thinking;
        },
      ),
      toggle(
        "Wrap",
        () => wrap,
        () => {
          wrap = !wrap;
        },
      ),
      expand,
      btn("Copy log previews", async () => {
        try {
          await navigator.clipboard.writeText(previews);
          ctx.toast("Copied log previews");
        } catch {
          ctx.toast("Could not copy log previews", { kind: "error" });
        }
      }),
    );
    const content = h("div", { class: "pl-log" }, summary, categories, tools, notice, list);
    const drawer = ui.drawer({
      title: "Full log · " + (t.title || t.id),
      content,
      onClose: () => {
        closed = true;
        onClose();
      },
    });
    content.closest(".v2-drawer")?.classList.add("pl-wide-drawer");
    function routing() {
      const c = { ...t, ...meta },
        old = new Set(
          Array.from(summary.querySelectorAll("details"))
            .filter((d) => d.open)
            .map((d) => d.dataset.section),
        );
      const key = document.activeElement?.dataset.focusKey;
      summary.textContent = "";
      summary.append(
        h("h3", {}, "Worker routing"),
        row(
          status(c.status),
          chip(harness[c.launch_harness || p.launch_harness] || c.launch_harness || p.launch_harness),
          chip(c.cli && "CLI: " + c.cli),
          chip(c.model),
          chip(c.effort),
          chip((c.duration_ms ?? c.durationMs) != null && "Elapsed: " + elapsed(c.duration_ms ?? c.durationMs)),
          chip(c.worktreePath || c.worktree),
        ),
      );
      function section(name, body) {
        summary.append(
          h(
            "details",
            { "data-section": name, open: old.has(name) },
            h("summary", { "data-focus-key": "routing:" + name }, name),
            body,
          ),
        );
      }
      if (c.attempts?.length) {
        const table = h(
          "table",
          {},
          h(
            "thead",
            {},
            h(
              "tr",
              {},
              ...["Attempt", "CLI", "Model", "Pool", "Duration", "Exit", "Outcome", "Reason"].map((x) =>
                h("th", { scope: "col" }, x),
              ),
            ),
          ),
        );
        const body = h("tbody");
        c.attempts.forEach((a, i) =>
          body.append(
            h(
              "tr",
              {},
              ...[
                i + 1,
                a.cli || a.provider,
                a.model,
                a.pool,
                elapsed(a.durationMs ?? a.duration_ms),
                a.exitCode ?? a.exit_code,
                a.outcome,
                a.reason,
              ].map((x) => h("td", {}, x ?? "—")),
            ),
          ),
        );
        table.append(body);
        section("Attempt & relay history", h("div", { class: "pl-table-wrap" }, table));
      }
      if (c.finalResult || c.finalAnswerPreview)
        section("Final result", h("pre", {}, c.finalResult || c.finalAnswerPreview));
      restore(summary, key);
    }
    function render() {
      const key = document.activeElement?.dataset.focusKey;
      const stream = entries.filter((e) => thinking || e.group !== "Thinking");
      for (const [name, b] of filters) {
        const count =
          name === "Raw .log"
            ? raw.length
            : name === "All"
              ? stream.length
              : stream.filter((e) => e.group === name).length;
        b.textContent = `${name} (${num(count)})`;
        b.setAttribute("aria-pressed", category === name);
      }
      list.textContent = "";
      list.setAttribute("data-wrap", wrap);
      const shown = [],
        term = search.value.trim().toLowerCase();
      (category === "Raw .log" ? raw.map((text) => ({ text, group: category })) : stream).forEach((e, i) => {
        if ((category !== "All" && category !== e.group) || !e.text.toLowerCase().includes(term)) return;
        shown.push(e.text);
        const key = "line:" + e.key + ":" + i;
        const detail = ["Thinking", "Tools"].includes(e.group)
          ? h(
              "details",
              { open: opened.get(key) ?? expanded },
              h("summary", { "data-focus-key": key }, e.group + " · " + e.text.slice(0, 100)),
              h("pre", {}, e.text),
            )
          : h("pre", {}, e.text);
        detail.addEventListener("toggle", () => {
          if (list.contains(detail)) opened.set(key, detail.open);
        });
        list.append(h("div", { class: "pl-line" }, h("span", {}, i + 1), detail));
      });
      previews = shown.join("\n");
      if (!shown.length) list.append(h("p", {}, term ? "No lines match this filter." : "No output in this view."));
      restore(list, key);
    }
    async function refresh(next) {
      if (next) t = next;
      const request = ++seq;
      try {
        const d = await api.get("/api/swarm/task_log", { pipeline_id: pid(p), task_id: t.id, limit: 800 });
        if (closed || request !== seq) return;
        if (d.available === false) throw new Error(d.reason || "No archived log available");
        meta = d.meta || {};
        entries = (d.entries || []).map(logLine);
        raw = Array.isArray(d.raw_tail)
          ? d.raw_tail
          : String(d.raw_tail || "")
              .split(/\r?\n/)
              .filter(Boolean);
        notice.textContent = "";
        routing();
        render();
      } catch (e) {
        if (!closed && request === seq) {
          notice.textContent = "";
          ui.error(notice, { what: "Could not load task log", why: e.message, onRetry: () => refresh() });
        }
      }
    }
    routing();
    render();
    notice.textContent = "Loading task log…";
    refresh();
    return {
      close: drawer.close,
      poll(rows) {
        const next = rows.find((r) => pid(r) === pid(p))?.tasks?.find((x) => x.id === t.id);
        if (["running", "active"].includes(t.status) || ["running", "active"].includes(next?.status))
          return refresh(next);
      },
    };
  }

  let dispose;
  function mount(root, ctx) {
    const params = ctx.params,
      search = document.getElementById("page-search");
    let stored;
    try {
      stored = localStorage.getItem(limitKey);
    } catch {
      /* private storage */
    }
    const s = {
      date: dateOK(params.date) || params.date === "all" ? params.date : null,
      status: Object.hasOwn(labels, params.status) ? params.status : "all",
      q: params.q || "",
      page: Math.max(1, parseInt(params.page, 10) || 1),
      limit: sizes.includes(Number(params.limit ?? stored)) ? Number(params.limit ?? stored) : 15,
    };
    let reqSeq = 0,
      dead = false,
      lastGoodTs = null,
      data,
      month,
      calendarOpen = false,
      timer,
      log;
    const pipeOpen = new Map(),
      shell = h("div", { class: "t-pipelines" }),
      side = h("aside", { class: "pl-cal-panel" }),
      main = h("section", { class: "pl-main" }),
      list = h("div", { class: "pl-list" });
    root.append(shell);
    shell.append(side, main);
    main.append(list);
    const skeleton = ui.skeleton(list, 5, "cards");
    const update = (patch, replace = false) => {
      Object.assign(s, { page: 1 }, patch);
      ctx.setParams({ ...s }, { replace });
      if ("q" in patch && search) search.value = s.q;
      if ("date" in patch) month = null;
      load();
    };
    function input() {
      clearTimeout(timer);
      timer = setTimeout(() => update({ q: search.value.trim() }, true), 250);
    }
    if (search) {
      search.value = s.q;
      search.addEventListener("input", input);
    }
    const clear = () => update({ status: "all", q: "", date: "all" });
    function calendar() {
      const key = document.activeElement?.dataset.focusKey,
        scroll = side.querySelector(".pl-recent")?.scrollTop || 0;
      side.textContent = "";
      side.setAttribute("data-expanded", calendarOpen);
      side.append(
        btn(
          "Calendar",
          () => {
            calendarOpen = !calendarOpen;
            calendar();
          },
          { class: "btn pl-calendar-toggle", "aria-expanded": calendarOpen },
        ),
      );
      const panel = h("div", { class: "pl-calendar" }),
        m = localDate(month + "-01");
      function shift(n) {
        m.setMonth(m.getMonth() + n);
        month = dayKey(m).slice(0, 7);
        calendar();
      }
      panel.append(
        row(
          btn("←", () => shift(-1), { "aria-label": "Previous month" }),
          h("strong", {}, m.toLocaleDateString("en-GB", { month: "long", year: "numeric" })),
          btn("→", () => shift(1), { "aria-label": "Next month" }),
          btn("Today", () => update({ date: dayKey(new Date()) })),
        ),
      );
      const grid = h("div", { class: "pl-grid" }),
        dayMap = new Map(data.days.map((d) => [d.date, d]));
      for (const name of ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]) grid.append(h("span", {}, name));
      for (let i = 0; i < (m.getDay() + 6) % 7; i++) grid.append(h("span"));
      const daysInMonth = new Date(m.getFullYear(), m.getMonth() + 1, 0).getDate();
      for (let n = 1; n <= daysInMonth; n++) {
        const date = month + "-" + pad(n),
          d = dayMap.get(date) || {},
          count = d.total || 0,
          selected = date === data.selected;
        const breakdown = Object.keys(labels)
          .filter((k) => k !== "all" && d[k])
          .map((k) => `${num(d[k])} ${k}`)
          .join(", ");
        const title = `${date}: ${num(count)} pipeline${count === 1 ? "" : "s"}${breakdown ? " (" + breakdown + ")" : ""}`;
        const glyph =
          s.status === "running"
            ? "◐ "
            : s.status === "failed"
              ? "■ "
              : s.status === "completed"
                ? "● "
                : s.status === "cancelled"
                  ? "▲ "
                  : d.running
                    ? "◐ "
                    : d.failed
                      ? "■ "
                      : d.completed
                        ? "● "
                        : d.cancelled
                          ? "▲ "
                          : "";
        grid.append(
          h(
            "button",
            {
              type: "button",
              class: "pl-cal-day",
              "data-focus-key": "day:" + date,
              "data-date": date,
              "data-today": relativeDay(date) === "Today" || null,
              "aria-label": title,
              title,
              "aria-current": selected ? "date" : null,
              "aria-pressed": selected,
              disabled: !count && !selected,
              onclick: () => update({ date }),
            },
            n,
            count ? h("small", {}, glyph + num(count)) : null,
          ),
        );
      }
      const all = data.days.reduce((n, d) => n + d.total, 0),
        recent = h("div", { class: "pl-recent" });
      for (const d of data.days) {
        const rel = relativeDay(d.date);
        const breakdown = [d.running && "◐ " + num(d.running), d.completed && "● " + num(d.completed), d.failed && "■ " + num(d.failed)]
          .filter(Boolean)
          .join(" ");
        recent.append(
          h(
            "button",
            {
              type: "button",
              class: "btn pl-recent-item",
              "data-focus-key": "recent:" + d.date,
              "aria-pressed": d.date === data.selected,
              onclick: () => update({ date: d.date }),
            },
            h("span", { class: "pl-recent-date" }, rel ? `${rel} · ${d.date.slice(5)}` : d.date),
            h("small", { class: "pl-recent-meta" }, breakdown ? `${num(d.total)} (${breakdown})` : num(d.total)),
          ),
        );
      }
      panel.append(
        grid,
        btn(`All days (${num(all)})`, () => update({ date: "all" }), {
          "aria-pressed": data.selected === "all",
          "data-focus-key": "all-days",
        }),
        h("h3", {}, "Recent days"),
        recent,
      );
      side.append(panel);
      recent.scrollTop = scroll;
      restore(side, key);
    }
    function render() {
      const key = shell.contains(document.activeElement) ? document.activeElement?.dataset.focusKey : null;
      const { days, selected, counts, rows, page, total } = data;
      month ||= (dateOK(selected) ? selected : days[0]?.date || dayKey(new Date())).slice(0, 7);
      calendar();
      const older = days.find((d) => selected === "all" || d.date < selected),
        newer = days.filter((d) => selected !== "all" && d.date > selected).pop();
      const idx = days.findIndex((d) => d.date === selected),
        heading =
          selected === "all"
            ? "All days"
            : [
                localDate(selected).toLocaleDateString("en-GB", {
                  weekday: "short",
                  day: "numeric",
                  month: "short",
                  year: "numeric",
                }),
                relativeDay(selected),
              ]
                .filter(Boolean)
                .join(" · ");
      const nav = h(
        "div",
        { class: "pl-day-nav" },
        btn("← Older day", () => update({ date: older.date }), { disabled: !older }),
        h("div", {}, h("h2", {}, heading), idx >= 0 && h("small", {}, `Day ${idx + 1} of ${days.length}`)),
        btn("Newer day →", () => update({ date: newer.date }), { disabled: !newer }),
      );
      const bar = row();
      for (const [k, label] of Object.entries(labels)) {
        if (k === "cancelled" && !counts[k] && s.status !== k) continue;
        const count =
          counts[k] ?? (k === "all" ? Object.keys(labels).reduce((n, x) => n + (counts[x] || 0), 0) : 0);
        bar.append(
          btn(`${label} (${num(count)})`, () => update({ status: k }), {
            "data-focus-key": "status:" + k,
            "aria-pressed": s.status === k,
          }),
        );
      }
      const size = h(
        "select",
        {
          "aria-label": "Page size",
          "data-focus-key": "limit",
          onchange: () => {
            try {
              localStorage.setItem(limitKey, size.value);
            } catch {
              /* private storage */
            }
            update({ limit: Number(size.value) });
          },
        },
        ...sizes.map((n) => h("option", { value: n }, n + " / page")),
      );
      size.value = String(s.limit);
      bar.append(size);
      const chips = row(),
        active = [];
      if (s.q) active.push({ key: "q", label: s.q });
      if (s.status !== "all") active.push({ key: "status", label: labels[s.status] });
      if (dateOK(s.date)) active.push({ key: "date", label: selected });
      ui.chips(chips, active, (k) => update({ [k]: k === "q" ? "" : "all" }), clear);
      for (const b of chips.querySelectorAll("button"))
        b.setAttribute("data-focus-key", b.getAttribute("aria-label") || b.textContent);
      list.textContent = "";
      main.textContent = "";
      main.append(nav, bar, chips, list);
      if (!rows.length) {
        const first = !data.totalAll && !s.q && s.status === "all" && !dateOK(s.date) && !days.length;
        const other = days.filter((d) => d.date !== selected).reduce((n, d) => n + d.total, 0);
        ui.empty(
          list,
          first
            ? {
                title: "No pipelines yet",
                body: "Run a pipeline in Swarm to see its tasks and waves here.",
                actionLabel: "Open Swarm",
                onAction: () => {
                  location.hash = "#/swarm";
                },
              }
            : {
                title: "No matching pipelines",
                body: `No runs for ${active.map((f) => f.label).join(" · ") || "these filters"}.${other ? " " + num(other) + (other === 1 ? " run" : " runs") + " on other days." : ""}`,
                actionLabel: other ? "Show all days" : "Clear filters",
                onAction: other ? () => update({ date: "all" }) : clear,
              },
        );
      } else
        rows.forEach((p, i) =>
          list.append(
            card(p, i, pipeOpen, params.pipe, (p, t) => {
              log?.close();
              log = openLog(p, t, ctx, () => {
                log = null;
                restore(root, `log:${pid(p)}:${t.id}`);
              });
            }),
          ),
        );
      const pages = Math.max(1, Math.ceil(total / s.limit)),
        pager = h(
          "div",
          { class: "pl-pager" },
          h(
            "span",
            {},
            `Showing ${num(total ? (page - 1) * s.limit + 1 : 0)}–${num(Math.min(page * s.limit, total))} of ${num(total)} pipelines`,
          ),
          btn("Previous", () => update({ page: page - 1 }), { disabled: page <= 1 }),
        );
      let prev = 0;
      const numbers =
        pages <= 7
          ? Array.from({ length: pages }, (_, i) => i + 1)
          : [...new Set([1, page - 1, page, page + 1, pages])]
              .filter((n) => n >= 1 && n <= pages)
              .sort((a, b) => a - b);
      for (const n of numbers) {
        if (n - prev > 1) pager.append("…");
        pager.append(btn(String(n), () => update({ page: n }), { "aria-current": n === page ? "page" : null }));
        prev = n;
      }
      pager.append(btn("Next", () => update({ page: page + 1 }), { disabled: page >= pages }));
      main.append(pager);
      restore(shell, key);
    }
    async function load(poll = false) {
      if (dead) return;
      const seq = ++reqSeq;
      try {
        const d = await api.get(endpoint, { ...s, date: s.date || "latest", tz_offset: offset() });
        if (dead || seq !== reqSeq) return;
        skeleton.cancel();
        data = normalize(d, s);
        if (!s.date && dateOK(data.selected) && (d.date || data.days.length)) {
          s.date = data.selected;
          month = null;
          ctx.setParams({ date: s.date }, { replace: true });
        }
        const maxPage = Math.max(1, Math.ceil(data.total / s.limit));
        if (data.page > maxPage) {
          s.page = maxPage;
          ctx.setParams({ page: maxPage }, { replace: true });
          return load(poll);
        }
        if (s.page !== data.page) {
          s.page = data.page;
          ctx.setParams({ page: s.page }, { replace: true });
        }
        render();
        lastGoodTs = Date.now() / 1000;
        ctx.setFreshness(lastGoodTs);
        if (poll) await log?.poll(data.rows);
      } catch (e) {
        if (dead || seq !== reqSeq) return;
        skeleton.cancel();
        if (lastGoodTs) ctx.setFreshness(lastGoodTs, { stale: true });
        else {
          list.textContent = "";
          ui.error(list, { what: "Could not load pipelines", why: e.message, onRetry: () => load() });
        }
        if (poll) throw e;
      }
    }
    // ctx.poll fires immediately in the shell. Start explicitly for passive schedulers too.
    const poller = ctx.poll(() => load(true), 5000);
    if (!reqSeq) load();
    dispose = () => {
      dead = true;
      reqSeq++;
      clearTimeout(timer);
      search?.removeEventListener("input", input);
      skeleton.cancel();
      poller?.stop();
      log?.close();
    };
  }
  window.V2.register({
    id: "pipelines",
    title: "Pipelines",
    group: "Work",
    keys: "h",
    purpose: "Browse pipeline history and DAG waves by day — inspect attempts, relays, and task logs.",
    mount,
    unmount() {
      dispose?.();
      dispose = null;
    },
    async navMeta() {
      try {
        const d = await api.get(endpoint, { limit: 1, tz_offset: offset() });
        return d.running_count > 0
          ? { text: String(d.running_count), state: "running" }
          : d.total_all > 0
            ? { text: String(d.total_all) }
            : {};
      } catch {
        return {};
      }
    },
  });
})();

// База счетов (0.56.0): общая страница /invoices и вкладка «Счета» в конкурсе — одна и та же таблица.
// Самостоятельный файл: на странице /invoices нет app.js.
"use strict";
const SBInvoices = (() => {
  const PF = "https://russiasupply.planfix.ru/task/";
  const BADGE = { new: "ocr", draft: "wait", topay: "warn", way: "ocr", stock: "ok", issue: "bad", closed: "muted", cancelled: "muted", skip: "muted" };
  const PAY = { full: ["ok", "оплачен"], part: ["warn", "частично"], none: ["bad", "не оплачен"], unknown: ["wait", "не отмечена"] };
  const FINAL = ["stock", "closed", "cancelled", "skip"];
  const CHIPS = [
    ["act", "В работе", (r) => !FINAL.includes(r.status)],
    ["unpaid", "Не оплачены", (r) => r.status !== "new" && (r.pay === "none" || r.pay === "part")],
    ["way", "В пути", (r) => r.status === "way"],
    ["stock", "На складе", (r) => r.status === "stock"],
    ["issue", "Вопрос", (r) => r.status === "issue"],
    ["new", "Новые, без заказа", (r) => r.status === "new"],
    ["nofile", "Нет файла счёта", (r) => !r.file && !["cancelled", "skip", "closed"].includes(r.status)],
    ["all", "Все", () => true],
  ];
  const money = (v) => v === null || v === undefined ? "" : new Intl.NumberFormat("ru-RU", { minimumFractionDigits: v % 1 ? 2 : 0, maximumFractionDigits: 2 }).format(v) + " ₽";
  const dmy = (iso) => iso ? iso.split("-").reverse().join(".") : "";
  const when = (ts) => ts ? new Date(ts * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "";

  function el(tag, attrs = {}, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") n.className = v; else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v === true ? "" : v);
    }
    for (const c of kids) if (c !== null && c !== undefined) n.append(c);
    return n;
  }
  async function api(client, path, query = {}, body = null) {
    const u = new URL(`/api/clients/${encodeURIComponent(client)}${path}`, location.origin);
    for (const [k, v] of Object.entries(query)) if (v) u.searchParams.set(k, v);
    const r = await fetch(u, body ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) } : {});
    if (r.status === 401) location.href = "/login?next=" + encodeURIComponent(location.pathname + location.search);
    let d = {};
    try { d = await r.json(); } catch (_) { /* не JSON */ }
    if (!r.ok) throw new Error(d.detail || `ошибка ${r.status}`);
    return d;
  }

  // internal — номер конкурса: только его счета (вкладка в конкурсе); пусто — все.
  function mount(root, { client, internal = "" }) {
    const S = { d: null, chip: "act", q: "", tender: "", sort: "at", desc: true, seq: 0, dead: false };
    const status = el("div", { class: "status" });
    const q = el("input", { type: "search", placeholder: internal ? "Поиск: поставщик, номер счёта, позиция" : "Поиск: конкурс, поставщик, номер счёта", oninput: () => { S.q = q.value.trim().toLowerCase().replace(/ё/g, "е"); draw(); } });
    const chips = el("div", { class: "chip-row small" });
    const sum = el("div", { class: "inv-sum" });
    const table = el("table", { class: "inv-table" });
    const total = el("div", { class: "muted small inv-total" });
    const synced = el("span", { class: "muted small" });
    const title = el("h2", { text: internal ? `Счета ${internal} ` : "Счета " }, synced);
    const refresh = el("button", { class: "btn ghost small", type: "button", text: "↻ Обновить", title: "Загрузить свежие данные из ПланФикса", onclick: () => load(true) });
    const dlg = el("dialog", { class: "dlg inv-dlg" });
    const xls = el("a", { class: "btn ghost small", text: "Excel", title: "Скачать все счета таблицей",
      href: `/api/clients/${encodeURIComponent(client)}/invoices/export` + (internal ? "?internal=" + encodeURIComponent(internal) : "") });
    root.replaceChildren(
      el("div", { class: "section-head" }, title, el("div", { class: "section-tools" },
        el("button", { class: "btn small primary", type: "button", text: "+ Добавить", title: "Покупка без счёта и без задачи в ПланФиксе", onclick: () => edit(null) }), refresh, xls,
        internal ? el("a", { class: "btn ghost small", href: "/invoices?client=" + encodeURIComponent(client), target: "_blank", text: "Все конкурсы ↗" }) : null)),
      status, sum, el("div", { class: "cf-bar" }, chips, q), el("div", { class: "table-wrap" }, table), total, dlg);

    async function load(fresh = false) {
      const my = ++S.seq;
      refresh.disabled = true;
      say(S.d ? "Обновляю…" : "Загружаю счета. Первый раз — до минуты: заказы читаются из ПланФикса…");
      try {
        const d = await api(client, "/invoices", { internal, fresh: fresh ? "1" : "" });
        if (my !== S.seq || S.dead) return;
        S.d = d;
        say(d.planfix && d.error ? `ПланФикс не ответил: ${d.error}. Оплата и этапы — на ${when(d.synced_at) || "прошлую загрузку (её ещё не было)"}.` : "", true);
        synced.textContent = d.planfix && d.synced_at ? `· ПланФикс: ${when(d.synced_at)}` : "";
        draw();
      } catch (err) {
        if (my === S.seq && !S.dead) say("Не удалось загрузить счета: " + err.message, true);
      } finally { if (my === S.seq) refresh.disabled = false; }
    }
    function say(text, bad = false) { status.textContent = text; status.classList.toggle("error", Boolean(bad && text)); }

    function rows() {
      const f = CHIPS.find((c) => c[0] === S.chip)[2];
      const hay = (r) => [r.internal, r.supplier, r.number, r.title, r.positions, r.note, r.planfix_task].join(" ").toLowerCase().replace(/ё/g, "е");
      const base = S.d.rows.filter((r) => (!S.tender || r.internal === S.tender) && (!S.q || hay(r).includes(S.q)));
      const key = { internal: (r) => Number(r.internal.replace(/\D/g, "")) || 0, supplier: (r) => r.supplier.toLowerCase(), amount: (r) => r.amount || 0,
        left: (r) => r.left, at: (r) => r.at, date: (r) => r.inv_date, status: (r) => Object.keys(S.d.statuses).indexOf(r.status) }[S.sort];
      const list = base.filter(f).sort((a, b) => { const x = key(a), y = key(b); return (x < y ? -1 : x > y ? 1 : 0) * (S.desc ? -1 : 1); });
      return { base, list };
    }

    function draw() {
      const { base, list } = rows();
      drawSummary();
      chips.replaceChildren(...CHIPS.map(([k, text, f]) => el("button", { type: "button", class: "chip-btn" + (S.chip === k ? " on" : ""), "aria-pressed": String(S.chip === k),
        text: `${text} · ${base.filter(f).length}`, onclick: () => { S.chip = k; draw(); } })),
        ...(S.tender ? [el("button", { type: "button", class: "chip-btn on", text: `${S.tender} ✕`, title: "Показать все конкурсы", onclick: () => { S.tender = ""; draw(); } })] : []));
      const th = (k, text, cls) => el("th", { class: cls }, k ? el("button", { type: "button", class: "inv-sort", text: text + (S.sort === k ? (S.desc ? " ▼" : " ▲") : ""),
        onclick: () => { if (S.sort === k) S.desc = !S.desc; else { S.sort = k; S.desc = !["supplier", "status"].includes(k); } draw(); } }) : text);
      const body = el("tbody", {}, ...list.map(row));
      if (!list.length) body.append(el("tr", {}, el("td", { colspan: "9", class: "muted", text: S.d.rows.length ? "Нет счетов с таким отбором." :
        "Счетов пока нет. Они появляются из задач «# заказ» ПланФикса, из писем поставщиков и загруженных документов." })));
      table.replaceChildren(el("thead", {}, el("tr", {}, internal ? null : th("internal", "Конкурс"), th("supplier", "Поставщик"), th("date", "Счёт"), th("", "Позиции"),
        th("amount", "Сумма", "num"), th("left", "Оплата", "num"), th("status", "Статус"), th("", "Файл и задача"), th("", ""))), body);
      const money2 = (k) => list.reduce((s, r) => s + (r[k] || 0), 0);
      total.textContent = list.length ? `Показано: ${list.length} · сумма ${money(Math.round(money2("amount") * 100) / 100)} · осталось оплатить ${money(Math.round(money2("left") * 100) / 100)}` : "";
    }

    // Готовность: сколько заказов конкурса на складе. Позиции, которые ещё не заказали, сюда не попадают.
    function drawSummary() {
      const list = S.d.summary.filter((s) => s.total && (internal || S.tender === s.internal || !s.ready)).slice(0, internal || S.tender ? 5 : 12)
        .filter((s) => !S.tender || s.internal === S.tender);
      if (!list.length) return sum.replaceChildren();
      sum.replaceChildren(...list.map((s) => {
        const pct = Math.round(100 * s.stock / s.total);
        return el("button", { type: "button", class: "inv-card" + (s.ready ? " ready" : ""), title: internal ? "" : "Показать счета этого конкурса", onclick: () => { if (!internal) { S.tender = S.tender === s.internal ? "" : s.internal; S.chip = "all"; draw(); } } },
          el("div", { class: "inv-card-h" }, el("b", { text: s.internal }), el("span", { text: s.ready ? "всё заказанное на складе" : `на складе ${s.stock} из ${s.total}` })),
          el("div", { class: "inv-bar" }, el("span", { style: `width:${pct}%` })),
          el("div", { class: "muted small", text: [`оплачено ${s.paid}`, s.unmarked ? `оплата не отмечена ${s.unmarked}` : "", s.left ? `осталось ${money(s.left)}` : "", s.issue ? `⚠ вопрос ${s.issue}` : "", s.new ? `новых счетов ${s.new}` : ""].filter(Boolean).join(" · ") }));
      }), el("div", { class: "muted small inv-hint", text: "Готовность — по оформленным заказам. Позиции, на которые заказа ещё нет, здесь не видны." }));
    }

    function row(r) {
      const st = el("td", {}, el("span", { class: "badge " + BADGE[r.status], text: S.d.statuses[r.status] }));
      if (r.stage) st.append(el("div", { class: "muted small", text: r.stage }));
      const pay = el("td", { class: "num" });
      if (PAY[r.pay] && r.status !== "new") {
        pay.append(el("span", { class: "badge " + PAY[r.pay][0], text: PAY[r.pay][1], title: r.pay === "unknown" ? "Этап уже после оплаты, а поле «Оплачено» в задаче пустое" : "" }));
        if (r.pay === "part") pay.append(el("div", { class: "small", text: `осталось ${money(r.left)}` }));
      }
      const inv = el("td", {}, el("div", { text: r.number ? "№ " + r.number : "—" }), r.inv_date ? el("div", { class: "muted small", text: "от " + dmy(r.inv_date) }) : null);
      const src = el("td", { class: "small" });
      if (r.file) src.append(el("div", {}, el("a", { target: "_blank", text: "🧾 счёт", title: r.file.split("/").pop(), href: `/api/clients/${encodeURIComponent(client)}/docs/file?` + new URLSearchParams({ folder: r.folder, path: r.file }) })));
      if (r.planfix_task) src.append(el("div", {}, el("a", { target: "_blank", rel: "noopener", href: PF + r.planfix_task, text: `задача ${r.planfix_task} ↗`, title: r.title })));
      const sup = el("td", {}, el("div", { text: r.supplier || "—" }));
      if (r.note) sup.append(el("div", { class: "small inv-note", text: "💬 " + r.note }));
      for (const w of r.warn) sup.append(el("div", { class: "small warn-text", text: "⚠ " + w }));
      return el("tr", { class: ["closed", "cancelled", "skip"].includes(r.status) ? "inv-off" : null },
        internal ? null : el("td", {}, el("b", { text: r.internal })), sup, inv, el("td", { class: "small", text: r.positions }),
        el("td", { class: "num", text: money(r.amount) }), pay, st, src,
        el("td", {}, el("button", { class: "btn ghost small", type: "button", text: "✎", title: "Исправить", "aria-label": "Исправить счёт", onclick: () => edit(r) })));
    }

    function edit(r) {
      const pf = Boolean(r && r.planfix_task);
      const err = el("div", { class: "status error" });
      const inputs = {};
      const field = (k, label, value, opt = {}) => {
        inputs[k] = el("input", { type: "text", value: value ?? "", disabled: opt.off, placeholder: opt.ph || "" });
        return el("label", {}, el("span", { class: "label", text: label }), inputs[k]);
      };
      const num = (v) => v === null || v === undefined ? "" : String(v).replace(".", ",");
      // С задачей: ведёт ПланФикс; здесь — только «на складе» ↔ «закрыт».
      const allowed = pf ? (["stock", "closed"].includes(r.status) ? ["stock", "closed"] : [r.status]) : S.d.manual_statuses;
      const sel = el("select", { disabled: allowed.length < 2 }, ...allowed.map((s) => el("option", { value: s, text: S.d.statuses[s] })));
      sel.value = r ? r.status : "topay";
      const note = el("textarea", { rows: "2" });
      note.value = r ? r.note : "";
      const form = el("form", { class: "inv-form", onsubmit: async (e) => {
        e.preventDefault();
        const body = { note: note.value, positions: inputs.positions.value };
        if (r) body.id = r.id;
        if (!sel.disabled) body.status = sel.value;
        if (!pf) for (const k of ["supplier", "number", "inv_date", "amount", "paid"]) body[k] = inputs[k].value.trim();
        if (!inputs.internal.disabled) body.internal = inputs.internal.value.trim();
        err.textContent = "";
        try { await api(client, "/invoices/save", {}, body); dlg.close(); load(); } catch (x) { err.textContent = x.message; }
      } },
        el("div", { class: "section-head" }, el("h2", { text: r ? "Счёт" : "Новая строка" }), el("button", { class: "btn ghost small", type: "button", text: "Закрыть", onclick: () => dlg.close() })),
        pf ? el("div", { class: "notice small", text: "Поставщик, номер, сумма, оплата и этап этого счёта ведутся в задаче ПланФикса — меняйте их там, сюда они подтянутся." }) : null,
        el("div", { class: "inv-grid" },
          field("internal", "Конкурс", r ? r.internal : internal, { off: pf || Boolean(internal) || Boolean(r && r.file), ph: "К954" }),
          field("supplier", "Поставщик", r && r.supplier, { off: pf }), field("number", "Номер счёта", r && r.number, { off: pf }),
          field("inv_date", "Дата счёта", r ? dmy(r.inv_date) : "", { off: pf, ph: "28.12.2026" }), field("amount", "Сумма, ₽", num(r && r.amount), { off: pf }),
          field("paid", "Оплачено, ₽", num(r && r.paid), { off: pf }), field("positions", "Позиции", r && r.positions, { ph: "5, 7" }),
          el("label", {}, el("span", { class: "label", text: "Статус" }), sel)),
        el("label", {}, el("span", { class: "label", text: "Примечание" }), note), err,
        el("div", { class: "mf-actions" }, el("button", { class: "btn primary", type: "submit", text: "Сохранить" }),
          r && r.source === "manual" && !pf && !r.file ? el("button", { class: "btn ghost", type: "button", text: "Удалить", onclick: async (e) => {
            const b = e.currentTarget;
            if (b.dataset.sure !== "1") { b.dataset.sure = "1"; b.textContent = "Точно удалить?"; return; }
            try { await api(client, "/invoices/delete", {}, { id: r.id }); dlg.close(); load(); } catch (x) { err.textContent = x.message; }
          } }) : null));
      dlg.replaceChildren(form);
      dlg.showModal();
    }

    load();
    return { load, destroy() { S.dead = true; if (dlg.open) dlg.close(); root.replaceChildren(); } };
  }

  async function page() {
    const root = document.getElementById("inv-root");
    const p = new URLSearchParams(location.search);
    let list;
    try {
      const r = await fetch("/api/clients");
      if (r.status === 401) { location.href = "/login?next=" + encodeURIComponent(location.pathname + location.search); return; }
      list = (await r.json()).clients || [];
    } catch (_) { root.textContent = "Сайт не ответил. Обновите страницу."; return; }
    if (!list.length) { root.textContent = "Нет доступных клиентов."; return; }
    const sel = document.getElementById("inv-client");
    sel.replaceChildren(...list.map((c) => el("option", { value: c.id, text: c.name })));
    sel.value = list.some((c) => c.id === p.get("client")) ? p.get("client") : list[0].id;
    document.getElementById("inv-client-box").hidden = list.length < 2;
    let cur = null;
    const open = () => {
      if (cur) cur.destroy();
      history.replaceState(null, "", "/invoices?client=" + encodeURIComponent(sel.value));
      cur = mount(root, { client: sel.value });
    };
    sel.addEventListener("change", open);
    open();
  }
  return { mount, page };
})();

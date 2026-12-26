"""
«Карта исполнения контракта» (0.53.0) — расчёт отчёта вкладки «Отчёты». ТЗ — страница Notion с тем же названием.

Правила:
- срок поставки — «Дата окончания поставки» проекта ПланФикса; допсоглашение меняет срок, только когда его дату вписали
  в условия отчёта (проект допсоглашения сам по себе срок не сдвигает);
- прогноз прихода заказа — «Планируемая дата комплектации заказа». Она прошла, а заказ не закрыт, — прогноз устарел:
  раньше сегодняшнего дня заказ уже не придёт, поэтому считаем «не раньше сегодня» и помечаем;
- отгрузки — из спецификации NocoDB (старая база «Наша», только чтение): «Номер отгрузки», «Отгружено заказчику?»,
  «Ссылка на заказ», «Цена по договору за позицию». Спецификации нет — одна расчётная отгрузка на все заказы;
- прогноз поставки партии — приход её последнего заказа (но не раньше сегодня) + «Срок логистики (дней)» проекта;
- срок поставки не заполнен в ПланФиксе — берётся из «Срока поставки» NocoDB, если там одна понятная дата;
- пени считаются по отгрузке один раз, сколько бы заказов её ни задержало: дни со следующего после срока по день
  отгрузки включительно × ставка × база. От всей цены — по самой поздней партии (дни совпадают), от просроченной
  части — сумма по партиям. Ставку и базу сайт не угадывает: не вписаны — суммы нет, только дни.
Модуль ничего не читает и не пишет — только считает (проверка — на примере ТЗ: 70 000 ₽).
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from . import planfix as pf

TPL_ORDER, TPL_CLAIM = 212, 18928
ST_DONE, ST_CANCELLED = {3, 6}, {7}
GROUPS = [("contract", "Заключение договора"), ("clarify", "Уточнения и аналоги"), ("orders", "Заказы поставщикам"),
          ("shipments", "Отгрузки заказчику"), ("claims", "Рекламации"), ("other", "Другие задачи")]
BASES = {"contract": "вся цена договора", "part": "стоимость просроченной части"}


def parse_date(value) -> date | None:
    if isinstance(value, dict):
        value = value.get("date") or value.get("datetime")
    s = str(value or "").strip()
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)", s)
    if m:
        y, mo, d = m.groups()
    else:
        m = re.match(r"(\d\d)[-.](\d\d)[-.](\d{4})", s)
        if not m:
            return None
        d, mo, y = m.groups()
    try:
        return date(int(y), int(mo), int(d))
    except ValueError:
        return None


def parse_money(value) -> float | None:
    s = re.sub(r"[\s\u00a0\u202f₽]|руб\.?", "", str(value if value is not None else ""))
    if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", s):          # 7,441,753.00
        s = s.replace(",", "")
    s = s.replace(",", ".")
    return float(s) if re.fullmatch(r"\d+(\.\d+)?", s) else None


def _fields(obj: dict) -> dict[int, dict]:
    return {c["field"]["id"]: c for c in obj.get("customFieldData") or [] if c.get("field")}


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _group(task: dict) -> str:
    tpl, name = (task.get("template") or {}).get("id"), str(task.get("name") or "").lower()
    if tpl == TPL_ORDER:
        return "orders"
    if tpl == TPL_CLAIM or "рекламац" in name:
        return "claims"
    if "отгруз" in name:
        return "shipments"
    if re.search(r"допсоглаш|доп\.\s*соглаш|договор", name):
        return "contract"
    if re.search(r"аналог|уточн|характерист", name):
        return "clarify"
    return "other"


def _bar(task: dict, group: str, deadline: date | None, today: date) -> dict:
    status = task.get("status") or {}
    f = _fields(task)
    name = re.sub(r"[⚠️\ufe0f]+", "", str(task.get("name") or "")).strip()
    done = status.get("id") in ST_DONE
    plan = parse_date((f.get(pf.T_ARRIVAL) or {}).get("value") or (f.get(pf.T_ARRIVAL) or {}).get("stringValue"))
    if group != "orders":
        plan = plan or parse_date(task.get("endDateTime"))
    fact = (parse_date(task.get("actualCompletionDate")) or parse_date(task.get("endDateTime"))) if done else None
    start = parse_date(task.get("dateTime")) or parse_date(task.get("startDateTime"))
    stale = bool(not done and plan and plan < today)
    end = fact or (max(plan, today) if plan else None)
    users = [u.get("name") for u in (task.get("assignees") or {}).get("users", []) if u.get("name")]
    supplier, _, content = name.partition(" ") if group == "orders" else ("", "", name)
    return {"id": task["id"], "label": f"№{task['id']}", "title": re.sub(r"\s+", " ", content or name).strip(),
            "supplier": supplier, "link": task.get("link") or "", "status": status.get("name") or "",
            "state": "done" if done else "work", "assignees": users, "start": _iso(start), "plan": _iso(plan),
            "fact": _iso(fact), "end": _iso(end), "stale": stale, "no_plan": not done and not plan,
            "late": max(0, (end - deadline).days) if end and deadline else 0}


def parse_term(text, signed: date | None) -> date | None:
    """Срок поставки из текста NocoDB: одна дата окончания или «N календарных дней с даты заключения». Неясно — None."""
    t = str(text or "")
    if re.search(r"расхожден\w*:", t, re.I):
        return None
    dates = {parse_date(x) for x in re.findall(r"\d\d\.\d\d\.\d{4}", t)} - {None}
    ends = {parse_date(x) for x in re.findall(r"(?:по|до|не позднее|[-–—])\s*(\d\d\.\d\d\.\d{4})", t, re.I)} - {None}
    if len(ends) == 1:
        return ends.pop()
    if len(dates) == 1:
        return dates.pop()
    m = re.search(r"(\d{1,3})\s*(?:\([^)]*\)\s*)?(календарных\s+)?дн\w*\s+(?:с|со|после|от)\s+(?:дат\w+|дня|момента)?\s*(?:заключ|подпис)", t, re.I)
    return signed + timedelta(days=int(m.group(1))) if m and signed and not dates and "заявк" not in t.lower() else None


SPEC_FIELDS = ["№", "Номер отгрузки", "Отгружено заказчику?", "Получено(КК)", "Ссылка на заказ", "Цена по договору за позицию",
               "Дата отгрузки"]


def spec_rows(records: list[dict]) -> list[dict]:
    yes = lambda v: str(v or "").strip().lower() in ("да", "true", "1")
    out = []
    for r in records:
        m = re.search(r"task/(\d+)", str(r.get("Ссылка на заказ") or ""))
        out.append({"n": str(r.get("№") or "").strip(), "ship": str(r.get("Номер отгрузки") or "").strip(),
                    "shipped": yes(r.get("Отгружено заказчику?")), "received": yes(r.get("Получено(КК)")),
                    "order": int(m.group(1)) if m else None, "sum": parse_money(r.get("Цена по договору за позицию")),
                    "date": parse_date(r.get("Дата отгрузки"))})
    return out


def penalty(deadline: date | None, ships: list[tuple[date, float | None]], terms: dict, contract_sum: float | None) -> dict:
    """Пени по партиям [(день поставки, стоимость)]. sum = None — не хватает ставки или базы."""
    late = [((d - deadline).days, d, v) for d, v in ships if deadline and d > deadline]
    kind, rate, cap = terms.get("base") or "contract", terms.get("rate"), terms.get("cap")
    if kind == "contract":
        late = late and [max(late, key=lambda x: x[0])]
        parts = [(n, terms.get("base_sum") or contract_sum) for n, _, _ in late]
    elif terms.get("base_sum"):                             # стоимость просроченной части вписана вручную
        late = late and [max(late, key=lambda x: x[0])]
        parts = [(n, terms["base_sum"]) for n, _, _ in late]
    else:
        parts = [(n, v) for n, _, v in late]
    known = bool(rate) and all(v for _, v in parts)
    full = [v * rate / 100 * n for n, v in parts] if known else []
    limited = [min(x, v * cap / 100) if cap else x for x, (_, v) in zip(full, parts)]
    days, last = (max(n for n, _ in parts), max(d for _, d, _ in late)) if late else (0, None)
    return {"days": days, "from": _iso(deadline + timedelta(days=1)) if days else None, "to": _iso(last), "rate": rate,
            "base": kind, "base_title": BASES[kind], "parts": [{"days": n, "base": v} for n, v in parts],
            "per_day": round(sum(v * rate / 100 for _, v in parts), 2) if known else None,
            "full": round(sum(full), 2) if known else None, "capped": known and sum(limited) < sum(full) - 0.005,
            "sum": round(sum(limited), 2) if known else None}


def link_orders(rows: list[dict], orders: list[dict]) -> tuple[list[dict], list[int]]:
    """Заказы, на которые спецификация не ссылается: сначала — по номеру позиции в названии («gluvex_01 п.53 …») к строке
    без заказа, иначе — отдельной строкой без партии. Иначе опоздавший заказ молча выпал бы из прогноза.
    Возвращает строки и номера незакрытых заказов без ссылки в спецификации."""
    linked = {r["order"] for r in rows}
    rows, loose = [dict(r) for r in rows], []
    for o in orders:
        if o["id"] in linked:
            continue
        m = re.search(r"п\.\s*(\d{1,3}(?:\s*,\s*(?:п\.\s*)?\d{1,3})*)(?!\d)", o["title"])
        nums = set(re.findall(r"\d+", m.group(1))) if m else set()
        hit = [r for r in rows if r["order"] is None and not r["shipped"] and r["n"] in nums]
        for r in hit:
            r["order"] = o["id"]
        if o["state"] != "done":
            loose.append(o["id"])
            if not hit:
                rows.append({"n": "", "ship": "", "shipped": False, "received": False, "order": o["id"], "sum": None, "extra": True})
    return rows, loose


def _shipments(rows: list[dict] | None, orders: list[dict], prep: int, today: date, shipped_on: date | None) -> list[dict]:
    """Партии: из спецификации, а без неё — одна расчётная на все заказы."""
    by_id = {o["id"]: o for o in orders}
    if not rows:
        if not orders:
            return []
        rows = [{"n": "", "ship": "", "shipped": False, "received": False, "order": o["id"], "sum": None} for o in orders]
        single = True
    else:
        single = False
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r["ship"], []).append(r)
    out = []
    for name, items in groups.items():
        rest = [r for r in items if not r["shipped"]]
        ids = sorted({r["order"] for r in items if r["order"] in by_id})
        wait = [by_id[i] for i in sorted({r["order"] for r in rest if r["order"] in by_id}) if by_id[i]["state"] != "done"]
        nowhere = [r["n"] for r in rest if r["order"] not in by_id and not r["received"]]
        blind = [o["id"] for o in wait if o["no_plan"]]
        dated = [o for o in wait if o["end"]]
        last = max(dated, key=lambda o: o["end"], default=None)
        done = not rest
        when = None if done else shipped_on or max(today, parse_date(last["end"]) if last else today) + timedelta(days=prep)
        if not done and not wait and len(nowhere) == len(rest):
            when = shipped_on                               # ни одного заказа ещё нет — прогнозировать не по чему
        ready = not done and not wait and not nowhere
        goods, left = [r for r in items if not r.get("extra")], [r for r in rest if not r.get("extra")]
        # Отгружена и дата вписана у всех позиций — у заказчика через «Срок логистики»; дата не вписана — неизвестно.
        sent = max(r["date"] for r in items) if done and all(r.get("date") for r in items) else None
        if sent:
            when = sent + timedelta(days=prep)
        # Сроки и суммы для пеней от просроченной части. Позиции без номера партии едут порознь — каждая со своим заказом.
        chunks: dict[date, list] = {}
        for r in items if sent else [r for r in left if when]:
            day = when
            if not name and not sent and not shipped_on and not single:
                o = by_id.get(r["order"])
                if (not o and not r["received"]) or (o and o["no_plan"]):
                    continue                                # прогноза нет — позиция названа в предупреждении
                day = max(today, parse_date(o["end"]) if o and o["state"] != "done" else today) + timedelta(days=prep)
            chunks.setdefault(day, []).append(r["sum"])
        if when and not chunks:
            chunks[when] = [None]
        out.append({"_parts": [(d, sum(v) if all(v) else None) for d, v in sorted(chunks.items())],
                    "id": f"ship-{name}" if name else "ship-0", "label": name or ("Партия" if single else "Без номера"),
                    "title": "все заказы (расчёт)" if single else f"поз.: {len(goods)}" + (f", осталось {len(left)}" if 0 < len(left) < len(goods) else ""),
                    "supplier": "", "link": "", "assignees": [],
                    "status": "Отгружена" if done or shipped_on else "Собрана, не отгружена" if ready and not single else "Ждёт заказы",
                    "state": "done" if done or shipped_on else "plan", "ready": ready and not shipped_on,
                    "start": _iso(sent) if done else _iso(shipped_on or max(today, parse_date(last["end"]) if last else today)) if when else None,
                    "plan": None if shipped_on else _iso(when), "fact": _iso(sent if done else shipped_on), "end": _iso(when),
                    "stale": False, "no_plan": not done and when is None, "late": 0, "orders": ids,
                    "wait": [o["id"] for o in wait], "last_order": last["id"] if last else None,
                    "nowhere": nowhere, "blind": blind,
                    "sum": round(sum(r["sum"] or 0 for r in goods), 2) if goods and all(r["sum"] for r in goods) else None,
                    "rest_sum": round(sum(r["sum"] or 0 for r in left), 2) if left and all(r["sum"] for r in left) else None})
    out.sort(key=lambda s: (s["id"] == "ship-0", s["label"]))
    return out


def build(data: dict, terms: dict | None, contract_sum: float | None, today: date, spec: list[dict] | None = None,
          registry: dict | None = None) -> dict:
    terms, registry = terms or {}, registry or {}
    project, pfields = data["project"], _fields(data["project"])

    def val(fid):
        return (pfields.get(fid) or {}).get("value")

    warnings: list[str] = []
    signed = parse_date(val(pf.P_SIGNED))
    base_deadline, source = parse_date(val(pf.P_DEADLINE)), "ПланФикс"
    noco_term = parse_term(registry.get("term"), signed)
    if not base_deadline and noco_term:
        base_deadline, source = noco_term, "NocoDB"
    elif base_deadline and noco_term and noco_term != base_deadline:
        warnings.append(f"Срок поставки расходится: в ПланФиксе {base_deadline:%d.%m.%Y}, по условию из NocoDB — "
                        f"{noco_term:%d.%m.%Y}. В расчёте — ПланФикс; сверьте с договором.")
    override = parse_date(terms.get("deadline"))
    deadline = override or base_deadline
    prep_raw = val(pf.P_LOGISTICS)
    prep = int(prep_raw) if prep_raw not in (None, "") else None

    groups: dict[str, list[dict]] = {k: [] for k, _ in GROUPS}
    cancelled = 0
    for t in data["tasks"]:
        if (t.get("status") or {}).get("id") in ST_CANCELLED:
            cancelled += 1
            continue
        g = _group(t)
        groups[g].append(_bar(t, g, deadline, today))
    if signed:
        sign = str((pfields.get(pf.P_SIGN_STATUS) or {}).get("stringValue") or "")
        groups["contract"].insert(0, {
            "id": "contract", "label": "Договор", "title": f"№ {val(pf.P_NUMBER)}" if val(pf.P_NUMBER) else "",
            "supplier": "", "link": project.get("link") or "", "status": sign, "state": "done" if "двух сторон" in sign else "work",
            "assignees": [], "start": _iso(signed), "plan": None, "fact": _iso(signed), "end": _iso(signed),
            "stale": False, "no_plan": False, "late": 0})

    orders = groups["orders"]
    opened = [o for o in orders if o["state"] != "done"]
    shipped_on = parse_date(terms.get("shipped"))
    loose: list[int] = []
    if spec:
        spec, loose = link_orders(spec, orders)
    ships = _shipments(spec, orders, prep or 0, today, shipped_on)
    for s in ships:
        s["late"] = max(0, (parse_date(s["end"]) - deadline).days) if s["end"] and deadline else 0
    for o in orders:
        o["ships"] = [s["id"] for s in ships if o["id"] in s["orders"]]
    groups["shipments"] += ships
    pending = [s for s in ships if s["end"]]
    last = max(pending, key=lambda s: (s["state"] != "done", s["end"]), default=None)   # сначала — неотгруженные
    all_done = bool(ships) and all(s["state"] == "done" for s in ships)
    plan = [p for s in ships for p in s.pop("_parts")]
    fine = penalty(deadline, plan, terms, contract_sum)
    now = penalty(deadline, [(min(d, today), v) for d, v in plan], terms, contract_sum)

    if not deadline:
        warnings.append("Срок поставки не заполнен ни в ПланФиксе, ни (одной понятной датой) в NocoDB — просрочку посчитать нельзя.")
    if pending and not shipped_on and prep is None:
        warnings.append("В проекте не заполнен «Срок логистики (дней)» — прогноз посчитан без времени на доставку.")
    ready = [s["label"] for s in ships if s["ready"] and spec]
    if ready:
        warnings.append("Собраны, но не отгружены: " + ", ".join(ready) + " — все заказы этих партий получены.")
    marks = lambda ids: ", ".join(f"№{i}" for i in ids[:12]) + (" и ещё " + str(len(ids) - 12) if len(ids) > 12 else "")
    stale = [o["id"] for o in opened if o["stale"]]
    if stale:
        warnings.append("Дата прихода прошла, а заказ не закрыт: " + marks(stale)
                        + ". В расчёте — не раньше сегодняшнего дня; обновите даты в ПланФиксе.")
    if loose:
        warnings.append("В спецификации NocoDB нет ссылки на заказ: " + marks(loose) + ". В прогнозе учтены; впишите «Ссылку на заказ».")
    blind = [o["id"] for o in opened if o["no_plan"]]
    if blind:
        warnings.append("Нет даты прихода, в прогноз не вошли: " + marks(blind) + ".")
    nowhere = sorted({n for s in ships for n in s["nowhere"] if n}, key=lambda x: (len(x), x))
    if nowhere:
        warnings.append("Не получены и без действующего заказа, в прогноз не вошли — позиции: " + ", ".join(nowhere) + ".")
    if spec and any(s["state"] == "done" and not s["fact"] for s in ships):
        warnings.append("Не вписана «Дата отгрузки» в спецификации NocoDB: " + ", ".join(
            s["label"] for s in ships if s["state"] == "done" and not s["fact"]) + " — опоздали ли они, неизвестно, в пени не вошли.")
    if spec is None:
        warnings.append("Спецификация в NocoDB не прочитана — вместо партий одна расчётная отгрузка.")
    if not orders:
        warnings.append("В проекте ПланФикса нет задач-заказов.")
    for key, bars in groups.items():
        if key != "shipments":
            bars.sort(key=lambda b: (b["state"] == "done", b["start"] or ""))
    return {
        "project": {"id": project["id"], "name": project.get("name") or "", "link": project.get("link") or ""},
        "today": _iso(today), "signed": _iso(signed), "deadline": _iso(deadline), "deadline_source": source,
        "deadline_changed": bool(override and override != base_deadline), "prep_days": prep,
        "supply": str((pfields.get(pf.P_SUPPLY) or {}).get("stringValue") or ""), "contract_sum": contract_sum,
        "registry": {"term": str(registry.get("term") or "")[:600], "penalty": str(registry.get("penalty") or "")[:900]},
        "counts": {"orders": len(orders), "open": len(opened), "late": sum(1 for o in opened if o["late"]),
                   "cancelled": cancelled},
        "critical": last["last_order"] if last else None, "last_ship": last["id"] if last else None,
        "ship": last["end"] if last else None, "shipped": all_done, "from_spec": bool(spec),
        "penalty": fine, "penalty_now": now, "warnings": warnings,
        "groups": [{"key": k, "title": t, "bars": groups[k]} for k, t in GROUPS if groups[k] or k != "other"],
    }


def clean_terms(raw: dict) -> dict:
    """Условия из формы. Ошибка — ValueError с понятным текстом."""
    def number(name, title, top=None):
        s = str(raw.get(name) if raw.get(name) is not None else "").strip()
        if not s:
            return None
        v = parse_money(s.replace("%", ""))
        if v is None or v <= 0 or (top and v > top):
            raise ValueError(f"{title}: нужно число больше нуля" + (f" и не больше {top}" if top else ""))
        return v

    def day(name, title):
        s = str(raw.get(name) or "").strip()
        if not s:
            return None
        d = parse_date(s)
        if not d:
            raise ValueError(f"{title}: не понял дату «{s[:20]}»")
        return d.isoformat()

    base = raw.get("base") or "contract"
    if base not in BASES:
        raise ValueError("неизвестная база расчёта")
    out = {"rate": number("rate", "Ставка, % в день", 10), "base": base, "base_sum": number("base_sum", "Сумма базы"),
           "cap": number("cap", "Предел пеней, %", 100), "deadline": day("deadline", "Срок по допсоглашению"),
           "shipped": day("shipped", "Дата последней отгрузки"), "note": str(raw.get("note") or "").strip()[:500]}
    return out

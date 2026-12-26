"""
Вход для агента Тима (0.48.0): Тим отвечает в Telegram-группе по тендерам и берёт данные о закупках отсюда.

Пользователь 04.12.2026: группа в Telegram, где обсуждаются тендеры, — подключить Тима (@tim_russiasupply_bot), чтобы
отвечал на вопросы о текущих закупках: реестр конкурсов, документы закупки, цены и поставщики, напоминания о сроках.
В группе только сотрудники — Тиму видны все клиенты и конкурсы.

Как устроено:
  * Адреса /api/bot/... — ТОЛЬКО ЧТЕНИЕ (POST — /api/bot/ask, вопрос в чат по документам, и /api/bot/prompts,
    стандартные тексты промтов самого Тима: правку администратора он изменить не может). Ничего не меняют ни в NocoDB, ни в папках, писем не отправляют.
  * Вход — по ключу: заголовок «Authorization: Bearer <ключ>». Ключ — файл BOT_API_KEY_FILE в secrets/ (создаёт run.sh),
    в контейнере — /run/secrets/bot_api_key. Тот же ключ кладётся в настройки Тима. Нет файла / пустой — вход выключен.
  * Тим работает от имени служебной учётной записи «tim-bot» (роль «Закупщик», все клиенты): проходная
    (access.LoginMiddleware) пускает /api/bot/ по ключу без входа на сайт.
  * Ответы — компактный JSON: Тим передаёт их своей модели как результат инструмента.

Адреса:
  GET  /api/bot/tenders?q=&client=&days=&active=&limit=  — реестр конкурсов (всех клиентов), фильтры
  GET  /api/bot/deadlines?days=2                         — подача заявок в ближайшие N дней (для напоминаний)
  GET  /api/bot/tender?ref=К948[&client=main]            — карточка конкурса + письма поставщикам коротко
       (client — только если номер есть у нескольких клиентов: тогда ответ 409 со списком кандидатов)
  GET  /api/bot/prices?ref=К948                          — цены по позициям (лучшая цена, поставщики, интернет)
  GET  /api/bot/suppliers?ref=К948                       — запросы поставщикам: кто ответил, кто ждёт ответа
  GET  /api/bot/spec_by_order?order=94448              — запасной поиск спецификации по ссылке на заказ (0.51.1)
  GET  /api/bot/spec?ref=К954[&order=94448|&position=5] — спецификация для проверки заказов (0.51.0; у «Нашей» —
       из старой базы pf3o1felxit8s5b, где закупщики ведут фактический товар и замены)
  GET  /api/bot/prompts                                 — правки промтов Тима из админ-панели (0.54.0)
  POST /api/bot/prompts  {"prompts": {"tim.system": "…"}} — стандартные тексты Тима, чтобы админ видел их на сайте
  POST /api/bot/ask  {"ref": "К948", "question": "...", "chat": "<id чата Telegram>"}  — вопрос по документам
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from .analysis.run import MSK

PREFIX = "/api/bot/"
KEY_PATH = Path(os.environ.get("BOT_API_KEY_FILE_IN_CONTAINER", "/run/secrets/bot_api_key"))
# Служебная учётная запись Тима: роль «Закупщик» (просмотр, чат, цены), все клиенты, все разделы включены.
BOT_USER = {"id": None, "login": "tim-bot", "role": "buyer", "clients": ["*"], "blocks_off": [], "must_change": 0}
MAX_ROWS = 100
_key_cache: tuple[float, str] = (0.0, "")


# ---------- ключ ----------

def _key() -> str:
    """Ключ из файла (перечитывается, если файл поменяли). Пусто — вход для Тима выключен."""
    global _key_cache
    try:
        mtime = KEY_PATH.stat().st_mtime
    except OSError:
        return ""
    if mtime != _key_cache[0]:
        try:
            _key_cache = (mtime, KEY_PATH.read_text(encoding="utf-8").strip())
        except OSError:
            return ""
    return _key_cache[1]


def key_ok(authorization: str | None) -> bool:
    """Заголовок «Authorization: Bearer <ключ>» совпадает с ключом (сравнение за одинаковое время)."""
    key = _key()
    if len(key) < 20:                      # нет ключа или слишком короткий — вход выключен
        return False
    got = (authorization or "").strip()
    if got.lower().startswith("bearer "):
        got = got[7:].strip()
    return hmac.compare_digest(got.encode("utf-8"), key.encode("utf-8"))


def _require_key(request: Request) -> None:
    # Проверка и здесь, а не только в проходной: при LOGIN_REQUIRED=0 (ноутбук) проходной нет.
    if not key_ok(request.headers.get("authorization")):
        raise HTTPException(401, "нужен ключ Тима (Authorization: Bearer …)")


router = APIRouter(prefix="/api/bot", dependencies=[Depends(_require_key)])


# ---------- реестр ----------

def _m():
    from . import main          # main подключает этот модуль — берём его функции при вызове, а не при импорте
    return main


def _today():
    return datetime.now(MSK).date()


def _compact(client, t: dict) -> dict:
    """Строка реестра для Тима: только то, что нужно для ответа."""
    dl = t.get("deadline_at") or {}
    price = t.get("price") or {}
    return {
        "client": client.id, "client_name": client.name,
        "internal": t.get("internal") or "", "number": t.get("number") or "",
        "customer": t.get("customer_full") or t.get("customer") or "",
        "subject": t.get("subject_full") or t.get("title") or "",
        "stage": t.get("stage_full") or t.get("stage") or "",
        "deadline": (dl.get("date", "") + (" " + dl["time"] if dl.get("time") else "")
                     + (" (местное)" if dl.get("local") else "")) if dl else "",
        "deadline_text": t.get("deadline_full") or t.get("deadline") or "",
        "nmc": ({"value": price.get("value"), "currency": price.get("currency"), "vat": price.get("vat")}
                if price else None),
        "result": t.get("result") or "",
        "participants": t.get("participants") or [],
        "has_folder": bool(t.get("folder")),
        "_id": t.get("id"), "_folder": t.get("folder"), "_date": dl.get("date") if dl else None,
    }


def _public(row: dict) -> dict:
    return {k: v for k, v in row.items() if not k.startswith("_")}


async def _all_rows(client_id: str | None = None) -> tuple[list[dict], list[str]]:
    """Конкурсы всех клиентов (или одного): строки реестра NocoDB и папки без записи. Ошибки — отдельным списком."""
    m = _m()
    from .config import load_clients
    clients = load_clients()
    if client_id:
        if client_id not in clients:
            raise HTTPException(404, f"клиент не найден: {client_id}")
        clients = {client_id: clients[client_id]}
    rows, errors = [], []
    for c in clients.values():
        try:
            data = await m.api_tenders(c.id)
        except Exception as exc:                       # один клиент не прочитался — остальные всё равно
            errors.append(f"{c.name}: {exc}")
            continue
        if data.get("noco_error"):
            errors.append(f"{c.name}: NocoDB — {data['noco_error']}")
        rows += [_compact(c, t) for t in data["tenders"]]
    return rows, errors


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().replace("ё", "е").split())


async def _find(ref: str, client: str = "") -> dict:
    """Конкурс по внутреннему номеру («К948», «948», «K-948») или номеру закупки; client — уточнить клиента, если номер
    есть у нескольких. Несколько — 409 со списком (Тим уточняет и повторяет с client=…)."""
    from .tenders import norm_number
    ref = (ref or "").strip()
    if not ref:
        raise HTTPException(400, "не указан конкурс (ref)")
    rows, _ = await _all_rows(client or None)
    norm = norm_number(ref) if not re.fullmatch(r"\d{9,}", ref) else None
    hits = [r for r in rows if norm and norm_number(r["internal"]) == norm]
    if not hits:
        digits = re.sub(r"\D", "", ref)
        hits = [r for r in rows if digits and len(digits) >= 6 and digits in re.sub(r"\D", "", r["number"])]
    if not hits:
        raise HTTPException(404, f"конкурс «{ref}» не найден в реестре и папках")
    if len(hits) > 1:
        # Один номер у разных клиентов — список кандидатов; Тим повторяет запрос с client=<client из списка>.
        raise HTTPException(409, {"detail": f"«{ref}» — несколько конкурсов, уточните",
                                  "candidates": [_public(h) for h in hits[:10]]})
    return hits[0]


@router.get("/tenders")
async def bot_tenders(q: str = "", client: str = "", days: int | None = None, active: bool = False,
                      result: str = "", limit: int = 30):
    """Реестр: q — поиск по номеру, заказчику, предмету, этапу; days — подача в ближайшие N дней;
    active — только с подачей сегодня и позже; result — «выиграли» / «проиграли» / «не участвовали»."""
    rows, errors = await _all_rows(client or None)
    today = _today()
    if q:
        words = _norm(q).split()
        rows = [r for r in rows if all(w in _norm(" ".join([r["internal"], r["number"], r["customer"], r["subject"],
                                                            r["stage"], r["client_name"]])) for w in words)]
    if days is not None or active:
        until = today + timedelta(days=max(0, days)) if days is not None else None
        rows = [r for r in rows if r["_date"] and r["_date"] >= today.isoformat()
                and (until is None or r["_date"] <= until.isoformat())]
        rows.sort(key=lambda r: r["deadline"])
    if result:
        rows = [r for r in rows if _norm(result) in _norm(r["result"])]
    limit = max(1, min(limit, MAX_ROWS))
    return {"today": today.isoformat(), "total": len(rows), "shown": min(len(rows), limit),
            "tenders": [_public(r) for r in rows[:limit]], "errors": errors}


@router.get("/deadlines")
async def bot_deadlines(days: int = 2):
    """Для напоминаний: подача заявок сегодня … через N дней, без итога («выиграли/проиграли»), по сроку."""
    rows, errors = await _all_rows()
    today = _today()
    until = (today + timedelta(days=max(0, min(days, 30)))).isoformat()
    rows = [r for r in rows if r["_date"] and today.isoformat() <= r["_date"] <= until and not r["result"]]
    rows.sort(key=lambda r: r["deadline"])
    for r in rows:
        r["days_left"] = (datetime.fromisoformat(r["_date"]).date() - today).days
    return {"today": today.isoformat(), "days": days, "tenders": [_public(r) for r in rows], "errors": errors}


# ---------- один конкурс ----------

def _short(value, limit: int = 700) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    value = " ".join(value.split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _letters(client_id: str, internal: str) -> dict:
    m = _m()
    s = m.api_requests_summary(client_id, internal)
    return {"suppliers_asked": s["sent"], "suppliers_answered": s["answered"], "waiting_our_reply": s["waiting"],
            "letters_in": s["letters"]}


@router.get("/tender")
async def bot_tender(ref: str, client: str = ""):
    """Карточка: поля «Реестра конкурсов» (непустые), ссылка на процедуру, коротко о письмах поставщикам."""
    m = _m()
    row = await _find(ref, client)
    out = {"tender": _public(row)}
    if str(row["_id"]).isdigit():
        card = await m.api_tender(row["client"], int(row["_id"]))
        out["fields"] = {f["title"]: _short(f["value"]) for f in card["fields"] if f["value"] not in (None, "", [])}
        out["procedure_link"] = card["links"].get("procedure", "")
    if row["internal"]:
        out["letters"] = await asyncio.to_thread(_letters, row["client"], row["internal"])
    return out


def _price(x: float | None) -> float | None:
    return round(x, 2) if isinstance(x, (int, float)) else None


@router.get("/prices")
async def bot_prices(ref: str, position: str = "", client: str = ""):
    """Цены по позициям: НМЦ, лучшая цена и откуда, поставщики, интернет (РФ, зарубеж), «не проверено».
    position — номер позиции или слово из названия (тогда — только подходящие позиции)."""
    m = _m()
    row = await _find(ref, client)
    if not row["_folder"]:
        raise HTTPException(404, f"у конкурса {row['internal'] or ref} нет папки с документами — цен нет")
    record = int(row["_id"]) if str(row["_id"]).isdigit() else None
    data = await m.api_prices_summary(row["client"], row["_folder"], record)
    rows = data["rows"]
    if position:
        p = _norm(position)
        rows = [r for r in rows if r["n"] == position.strip() or p in _norm(r["name"] + " " + r["brand_model"])]
    shops = lambda items, k=3: [{"price_rub": _price(a.get("price_rub")), "shop": a.get("domain") or "NocoDB",
                                 "url": a.get("url") or ""} for a in items[:k]]
    return {
        "tender": _public(row), "noco_error": data.get("noco_error", ""), "has_positions": data["has_positions"],
        "search_done_at": data.get("report_at", ""),
        "positions": [{
            "n": r["n"], "name": r["name"], "brand_model": r["brand_model"], "qty": r["qty"], "unit": r["unit"],
            "nmc_per_unit_rub": _price(r["nmc"]),
            "best": ({"price_rub": _price(r["best"]["price_rub"]), "source": r["best"]["source"],
                      "url": r["best"]["url"] or ""} if r["best"] else None),
            "best_to_nmc": r["ratio"],
            "suppliers": [{"supplier": s["supplier"], "price_rub": _price(s.get("price_rub")),
                           "exact_match": s.get("match") == "exact", "vat": s.get("vat") or "",
                           "source": s.get("source", "")} for s in r["suppliers"][:5]],
            "internet_rf": shops(r["rf"]), "internet_abroad": shops(r["abroad"]),
            "unverified": shops(r["unverified"], 2),
            "searched": r["searched"],
        } for r in rows[:60]],
    }


@router.get("/suppliers")
async def bot_suppliers(ref: str, client: str = ""):
    """Запросы цен поставщикам: сколько отправлено, кто ответил, где ждут нашего ответа."""
    m = _m()
    row = await _find(ref, client)
    if not row["internal"]:
        raise HTTPException(404, "у конкурса нет внутреннего номера — письма к нему не привязаны")
    s = await asyncio.to_thread(m.api_requests_summary, row["client"], row["internal"])
    fmt = lambda ts: datetime.fromtimestamp(ts, tz=MSK).strftime("%d.%m.%Y %H:%M") if ts else ""
    return {
        "tender": _public(row), "suppliers_asked": s["sent"], "suppliers_answered": s["answered"],
        "waiting_our_reply": s["waiting"], "letters_in": s["letters"],
        "threads": [{"supplier": t["supplier_name"], "email": t["to"], "letters_out": t["out"], "letters_in": t["in"],
                     "last_at": fmt(t["last_at"]), "last_from": "поставщик" if t["last_from"] == "supplier" else "мы",
                     "waiting_our_reply": t["waiting"], "positions": t["positions"], "buyer": t["owner"]}
                    for t in s["threads"][:30]],
    }


# ---------- спецификация для проверки заказов (0.51.0) ----------

# Пользователь 17.12.2026: проверка заказов Тимом берёт спецификацию из СТАРОЙ базы «Наша» (pf3o1felxit8s5b) —
# там закупщики отмечают фактический товар и согласованные замены; сайт с 0.17.2 работает с копией. Для других
# клиентов — их собственная база. Переопределить — BOT_SPEC_BASE_<КЛИЕНТ> в .env (id базы p…).
SPEC_BASES = {"main": "pf3o1felxit8s5b"}
SPEC_MAX_ROWS = 300
SPEC_NEVER = ("прибыл", "марж")   # колонки, которые Тиму не отдаются ни в каком виде


def _spec_base(client) -> str:
    env = os.environ.get(f"BOT_SPEC_BASE_{client.id.upper()}", "").strip()
    return env or SPEC_BASES.get(client.id, "") or client.nocodb.base_id


def _cell(value):
    """Значение ячейки для Тима: текст/число как есть (длинное — обрезать), связи и вложения — коротко."""
    if value in (None, "", [], {}):
        return None
    if isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, list):
        names = [str(v.get("title") or v.get("Title") or v.get("name") or "") if isinstance(v, dict) else str(v)
                 for v in value]
        return _short(", ".join(n for n in names if n), 400) or None
    if isinstance(value, dict):
        return _short(value.get("title") or value.get("Title") or value, 400) or None
    return _short(value, 1200)


def _num(it: dict) -> str:
    for k in ("№", "№ п/п", "N", "Номер позиции", "№ позиции"):
        if k in it:
            return str(it[k]).strip().rstrip(".")
    return ""


async def _spec_payload(noco, table_id: str, order: str = "", position: str = "") -> dict:
    """Строки таблицы спецификации: по ссылке на заказ, иначе по позиции, иначе все. Плюс краткий список всех
    позиций таблицы (№, марка/модель, наименование) — Тим по нему проверяет, та ли это спецификация (0.51.1)."""
    meta = await noco.table_meta(table_id)
    titles = [col["title"] for col in meta["columns"] if not any(w in col["title"].lower() for w in SPEC_NEVER)]
    rows = await noco.records(table_id)
    out = []
    for r in rows:
        item = {"_row": r.get("Id") or r.get("id")}
        for t in titles:
            v = _cell(r.get(t))
            if v is not None:
                item[t] = v
        out.append(item)
    index = [{"n": _num(it), "model": _short(it.get("Марка/модель") or "", 120),
              "name": _short(it.get("Наименование позиции") or it.get("Наименование по факту") or "", 120)}
             for it in out][:SPEC_MAX_ROWS]
    by_order = []
    if order.strip().isdigit():
        mark = f"task/{order.strip()}"
        by_order = [it for it in out if any(mark in str(v) for v in it.values())]
    how = "all"
    if by_order:
        out, how = by_order, "order"
    elif position:
        wanted = {p.strip() for p in re.split(r"[,;\s]+", position) if p.strip()}
        picked = [it for it in out if _num(it) in wanted]
        if not picked:
            p = _norm(position)
            picked = [it for it in out if p in _norm(" ".join(str(v) for v in it.values()))]
        out, how = picked, "position"
    return {"table_id": table_id, "title": meta["title"], "link": noco.table_link(table_id), "columns": titles,
            "total": len(out), "by_order": how == "order", "matched_by": how, "all_positions": index,
            "rows": out[:SPEC_MAX_ROWS]}


@router.get("/spec")
async def bot_spec(ref: str, position: str = "", order: str = "", client: str = ""):
    """Строки спецификации конкурса (все колонки таблицы, непустые значения). order — номер задачи-заказа ПланФикса:
    строки, где в колонке есть ссылка …/task/<номер>; position — номер позиции (через запятую) или слово из
    названия. Колонки с прибылью и маржой Тиму не отдаются никогда. Только чтение."""
    from dataclasses import replace
    from .config import load_clients
    from .nocodb import NocoClient
    from .noco_tables import own_table_async
    m = _m()
    row = await _find(ref, client)
    if not str(row["_id"]).isdigit():
        raise HTTPException(404, f"у конкурса {row['internal'] or ref} нет записи в реестре NocoDB — спецификации нет")
    c = load_clients()[row["client"]]
    record = await NocoClient(c.nocodb).record(c.nocodb.registry_table_id, int(row["_id"]))
    raw = m.spec_table_id(record.get(m.F_SPEC_LINK))
    base = _spec_base(c)
    settings = replace(c.nocodb, base_id=base)
    noco = NocoClient(settings)
    table_id = await own_table_async(settings, raw) if raw else None
    if not table_id and row["internal"]:
        table_id = await noco.find_table_by_title(row["internal"])
    if not table_id or str(table_id).startswith("pending:"):
        raise HTTPException(404, f"спецификация конкурса {row['internal'] or ref} не найдена в базе {base}")
    return {"tender": _public(row), "base": base, **(await _spec_payload(noco, table_id, order, position))}


SCAN_SECONDS = 100        # запасной поиск по всем спецификациям — не дольше (Тим ждёт до 150 с)
SCAN_PARALLEL = 4         # NocoDB: 5 запросов/с на данные — общая очередь в app/nocodb.py
_SPEC_TITLE = re.compile(r"^\s*[КK]\s?-?(\d{3,4})\b")


@router.get("/spec_by_order")
async def bot_spec_by_order(order: str, client: str = "main"):
    """Запасной поиск (0.51.1, пользователь 18.12.2026: «если название будет другое — есть механизм проверки?»):
    в названии задачи-заказа и её проекта нет «К…» — ищем строки со ссылкой …/task/<order> во ВСЕХ спецификациях
    базы проверки (таблицы «К…», от новых к старым), до первой найденной. Одна выборка с условием на таблицу."""
    from dataclasses import replace
    from .config import load_clients
    from .nocodb import NocoClient, NocoError
    if not order.strip().isdigit():
        raise HTTPException(400, "нужен номер задачи-заказа (order)")
    clients = load_clients()
    if client not in clients:
        raise HTTPException(404, f"клиент не найден: {client}")
    c = clients[client]
    base = _spec_base(c)
    noco = NocoClient(replace(c.nocodb, base_id=base))
    tables = []
    for t in await noco.base_tables():
        m = _SPEC_TITLE.match(t["title"] or "")
        if m:
            tables.append((int(m.group(1)), t["id"], t["title"].strip()))
    tables.sort(reverse=True)
    where = f"(Ссылка на заказ,like,%task/{order.strip()}%)"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SCAN_SECONDS
    found: list = []
    scanned = 0
    sem = asyncio.Semaphore(SCAN_PARALLEL)

    async def probe(tid: str, title: str):
        nonlocal scanned
        if found or loop.time() > deadline:
            return
        async with sem:
            if found or loop.time() > deadline:
                return
            try:
                data = await noco._get(f"/tables/{tid}/records", {"where": where, "limit": 1, "fields": "Id"})
            except (NocoError, Exception):          # нет колонки «Ссылка на заказ» и т. п. — таблицу пропускаем
                scanned += 1
                return
            scanned += 1
            if (data or {}).get("list"):
                found.append((tid, title))

    for i in range(0, len(tables), 40):            # пачками — чтобы остановиться вскоре после находки
        await asyncio.gather(*(probe(tid, title) for _, tid, title in tables[i:i + 40]))
        if found or loop.time() > deadline:
            break
    info = {"order": order, "base": base, "scanned": scanned, "tables": len(tables),
            "complete": bool(found) or scanned >= len(tables)}
    if not found:
        raise HTTPException(404, {"detail": f"задача {order} не найдена ни в одной спецификации базы {base} "
                                            f"(просмотрено {scanned} из {len(tables)})", **info})
    tid, title = found[0]
    return {**info, "tender": {"internal": title}, **(await _spec_payload(noco, tid, order, ""))}


# ---------- промты Тима (0.54.0) ----------

@router.get("/prompts")
def bot_prompts():
    """Правки из админ-панели («Промты для чат-бота Тим»). Тим спрашивает раз в полминуты."""
    from . import prompt_store
    return {"prompts": prompt_store.tim_prompts()}


@router.post("/prompts")
def bot_prompts_bases(data: dict = Body(...)):
    """Тим присылает свои стандартные тексты (файлы его папки config/), когда они отличаются от известных сайту."""
    from . import prompt_store
    texts = data.get("prompts")
    return {"accepted": prompt_store.tim_set_bases(texts if isinstance(texts, dict) else {})}


# ---------- вопрос по документам ----------

def _ask_sync(client_id: str, folder: str, question: str, owner: str) -> dict:
    """Чат по документам (app/chat.py) целиком, без потока: ответ, источники, модель."""
    from . import chat
    from .config import load_clients
    from .tenders import folder_path
    base = folder_path(load_clients()[client_id], folder)
    answer, notices, done, error = [], [], None, ""
    for line in chat.ask(client_id, folder, base, question, None, None, owner=owner, with_unowned=False):
        ev = json.loads(line)
        if ev["t"] == "text":
            answer.append(ev["text"])
        elif ev["t"] == "notice":
            notices.append(ev["text"])
        elif ev["t"] == "done":
            done = ev.get("meta") or {}
        elif ev["t"] == "error":
            error = ev.get("text", "ошибка")
    text = "".join(answer)
    # Источники: строка «файл, пункт: «цитата»» и найдена ли цитата дословно в этом файле (QuoteIndex.find → «ok»).
    sources = [{"text": s.get("text", ""), "quote_checked": s.get("quote_status") == "ok"}
               for s in ((done or {}).get("sources") or []) if isinstance(s, dict)]
    return {"answer": text, "sources": sources, "model": (done or {}).get("fallback") or (done or {}).get("model", ""),
            "notices": notices, "error": error}


@router.post("/ask")
async def bot_ask(data: dict = Body(...)):
    """Вопрос по документации конкурса. chat — id чата Telegram: у каждой группы своя история (8 последних вопросов),
    сотрудники на сайте её не видят и она не смешивается с их чатом."""
    question = str(data.get("question") or "").strip()
    if not question:
        raise HTTPException(400, "пустой вопрос")
    row = await _find(str(data.get("ref") or ""), str(data.get("client") or ""))
    if not row["_folder"]:
        raise HTTPException(404, f"у конкурса {row['internal'] or row['number']} нет папки с документами")
    chat_id = re.sub(r"[^\w\-]", "", str(data.get("chat") or "group"))[:40] or "group"
    result = await asyncio.to_thread(_ask_sync, row["client"], row["_folder"], question, f"tg:{chat_id}")
    return {"tender": _public(row), **result}

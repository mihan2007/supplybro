"""
Вход для агента Тима (0.48.0): Тим отвечает в Telegram-группе по тендерам и берёт данные о закупках отсюда.

Пользователь 04.12.2026: группа в Telegram, где обсуждаются тендеры, — подключить Тима (@tim_russiasupply_bot), чтобы
отвечал на вопросы о текущих закупках: реестр конкурсов, документы закупки, цены и поставщики, напоминания о сроках.
В группе только сотрудники — Тиму видны все клиенты и конкурсы.

Как устроено:
  * Адреса /api/bot/... — ТОЛЬКО ЧТЕНИЕ (единственный POST — /api/bot/ask, вопрос в чат по документам). Ничего не
    меняют ни в NocoDB, ни в папках, писем не отправляют.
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

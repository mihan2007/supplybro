"""
Заказы поставщикам (0.55.0): кнопка «Оформить заказ» в «Предложениях поставщиков».

Пользователь 28.12.2026: «добавь кнопку оформить заказ, летит письмо с просьбой выставить счёт; если был КП —
актуализировать; в таблице — статус, что заказ оформлен и что сделано (запрошен счёт / попросили обновить данные по
выставленному счёту / попросили новый счёт); подхватить ответное письмо; подготовить всё, чтобы быстро поставить
задачу в ПланФиксе». «Заказчику» в сообщении понято как «поставщику»: счёт выставляет он.

Письмо — одно из трёх (`MODES`):
  new     — просим выставить счёт (если цена из КП / прайса / письма — подтвердить её и выставить счёт);
  update  — счёт уже есть: просим подтвердить его или прислать обновлённый (цены, наличие, срок);
  reissue — просим выставить новый счёт взамен прежнего.
Режим подбирается по документу, из которого взята цена (`doc_kind`), закупщик может сменить; текст правится.

Письмо уходит через app/supplier_threads.reply (переписка с поставщиком уже есть и ящик свой) или
app/supplier_requests.send (новое письмо с меткой [SB-…]). Поэтому ответ привязывает к конкурсу обычный опрос почты
(app/mail_inbox), отдельного опроса для заказов нет: `sync` находит в переписке письма, пришедшие после нашей просьбы,
отмечает «ответил» и ищет среди вложений счёт (по имени файла, иначе по тексту).

Данные — app.db: `supplier_orders` (заказ: поставщик, позиции с ценами на момент заказа) и `supplier_order_events`
(что сделано, по порядку). Статус заказа не хранится, а считается по событиям (`_view`). NocoDB не меняется.
"""
from __future__ import annotations

import html
import json
import re
import time
from datetime import datetime
from pathlib import Path

from . import db, mail, mail_inbox, offers, pricelists, supplier_requests, supplier_threads

SCHEMA = """
CREATE TABLE IF NOT EXISTS supplier_orders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id     TEXT NOT NULL,
    base_id       TEXT NOT NULL DEFAULT '',
    record_id     INTEGER,
    internal      TEXT NOT NULL,
    folder        TEXT NOT NULL DEFAULT '',
    supplier_key  TEXT NOT NULL,
    supplier_name TEXT NOT NULL DEFAULT '',
    inn           TEXT NOT NULL DEFAULT '',
    thread_key    TEXT NOT NULL DEFAULT '',     -- переписка (supplier_threads), в которой ждём ответ
    to_addr       TEXT NOT NULL DEFAULT '',
    positions     TEXT NOT NULL DEFAULT '[]',   -- JSON: [{n, name, brand, qty, unit, price_rub, price_text, vat, file}]
    source_file   TEXT NOT NULL DEFAULT '',     -- документ поставщика, по которому заказ
    invoice_file  TEXT NOT NULL DEFAULT '',     -- счёт: путь в папке конкурса
    planfix_task  INTEGER,
    planfix_busy  REAL,                         -- задача создаётся (время начала) — защита от двойного нажатия
    cancelled_at  REAL,
    created_by    TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS supplier_orders_tender ON supplier_orders (client_id, internal);
CREATE TABLE IF NOT EXISTS supplier_order_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   INTEGER NOT NULL,
    at         REAL NOT NULL,
    by         TEXT NOT NULL DEFAULT '',
    kind       TEXT NOT NULL,                   -- ask / error / reply / invoice / planfix / cancel
    mode       TEXT NOT NULL DEFAULT '',        -- у ask / error: new / update / reissue
    request_id INTEGER,                         -- mail_requests.id нашего письма
    inbox_id   INTEGER,                         -- mail_inbox.id ответа
    text       TEXT NOT NULL DEFAULT '',
    file       TEXT NOT NULL DEFAULT '',
    UNIQUE (order_id, kind, inbox_id)
);
CREATE INDEX IF NOT EXISTS supplier_order_events_order ON supplier_order_events (order_id);
"""

MODES = {
    "new": {"title": "Выставить счёт", "done": "запрошен счёт", "subject": "Заказ, просим выставить счёт"},
    "update": {"title": "Обновить выставленный счёт", "done": "попросили обновить счёт",
               "subject": "Заказ, просим актуализировать счёт"},
    "reissue": {"title": "Выставить новый счёт", "done": "попросили новый счёт",
                "subject": "Заказ, просим выставить новый счёт"},
}
SENDING_STUCK = 600          # секунд: «отправляется» дольше — сайт перезапустили посреди отправки, итог неизвестен
_INVOICE_NAME = re.compile(r"(?<![а-яёa-z])(?:сч[её]т(?!чик|[её]тчик)|invoice)(?!-?\s*фактур)", re.I)
_KP_NAME = re.compile(r"(?<![а-яё])кп(?![а-яё])|коммерч|предложен|quotation|offer", re.I)
_INVOICE_TEXT = re.compile(r"сч[её]т(?:\s*-?\s*(?:оферта|договор))?\s*(?:на\s+оплату)?\s*(?:№|N\b|#)|"
                           r"(?:proforma\s+)?invoice\s*(?:no|№|#)", re.I)
_KP_TEXT = re.compile(r"коммерческое\s+предложение|\bquotation\b", re.I)
_inited = False


class OrderError(ValueError):
    pass


def init() -> None:
    global _inited
    if _inited:
        return
    supplier_threads.init()
    with db.connect() as con:
        con.executescript(SCHEMA)
    _inited = True


# ---------- документ поставщика: счёт или КП ----------

def doc_kind(folder: Path, rel: str, name: str = "", manual: bool = False) -> str:
    """invoice / kp / other — по имени файла, иначе по первым строкам документа."""
    if manual:
        return "other"
    name = name or Path(rel or "").name
    if name.lower() == "письмо.txt":
        return "other"
    if _INVOICE_NAME.search(name):
        return "invoice"
    if _KP_NAME.search(name):
        return "kp"
    path = folder / rel if rel else None
    if not path or not path.is_file():
        return "other"
    try:
        lines, _ = pricelists._doc_lines(path, folder)
    except Exception:                              # noqa: BLE001 — не прочитался: режим выберет закупщик
        return "other"
    head = "\n".join(lines[:60])
    inv, kp = _INVOICE_TEXT.search(head), _KP_TEXT.search(head)
    if inv and kp:
        return "invoice" if inv.start() < kp.start() else "kp"
    return "invoice" if inv else "kp" if kp else "other"


# ---------- позиции ----------

def _num(v) -> float | None:
    v = pricelists.parse_price(v)
    return float(v) if v and v > 0 else None


def _fmt(v) -> str:
    v = round(float(v), 3)
    s = f"{v:,.0f}" if v == int(v) else f"{v:,.3f}".rstrip("0")
    if "." in s and len(s.split(".")[1]) == 1:
        s += "0"
    return s.replace(",", "\u00a0").replace(".", ",")


def _price_text(o: dict) -> str:
    """Цена для письма — в валюте документа: поставщик узнаёт свою цифру, а не наш пересчёт по курсу ЦБ."""
    if not o.get("price_rub") and not o.get("price"):
        return ""
    cur = str(o.get("currency") or "RUB").upper()
    text = (f"{_fmt(o['price_rub'])} руб." if o.get("edited") or cur == "RUB" or not o.get("price")
            else f"{_fmt(o['price'])} {cur}")
    return text + (f" ({o['vat']})" if o.get("vat_known") and o.get("vat") else "")


def supplier_offers(table: dict, key: str, prefer: dict[str, str] | None = None, file: str = "") -> list[dict]:
    """Позиции, на которые у поставщика есть цена: первое предложение ячейки — то, что видно в таблице. file —
    документ, из карточки которого оформляют (0.55.1): его цены главнее. prefer — {№: документ}, строго эти."""
    out = []
    for p in table["positions"]:
        cell = (table["cells"].get(p["n"]) or {}).get(key) or []
        if prefer is not None and prefer.get(p["n"]):
            o = next((x for x in cell if x["file_id"] == prefer[p["n"]]), None)
        else:
            o = next((x for x in cell if file and x["file_id"] == file and x.get("price_rub")), None) or (cell or [None])[0]
        if not o or not o.get("price_rub"):
            continue
        out.append({"n": p["n"], "name": p["name"], "brand": p.get("brand") or "", "qty": p.get("qty"),
                    "unit": p.get("unit") or "", "price_rub": o["price_rub"], "price_text": _price_text(o),
                    "vat": o.get("vat") or "", "vat_known": bool(o.get("vat_known")), "file_id": o["file_id"],
                    # Неполное совпадение (аналог, другая модификация) — что именно предложил поставщик, его же словами.
                    "offer": "" if o.get("match") == "exact" or o.get("manual") else
                             " ".join(str(o.get("text") or "").split())[:300],
                    "file": o.get("file") or "", "confirmed": bool(o.get("confirmed")), "warn": o.get("warn") or [],
                    "manual": bool(o.get("manual"))})
    return out


def position_line(p: dict) -> str:
    name = p["name"] + (f" ({p['brand']})" if p.get("brand") and p["brand"].lower() not in p["name"].lower() else "")
    qty = " ".join(str(x) for x in (p.get("qty"), p.get("unit")) if x not in (None, ""))
    return (f"{p['n']}. {name}" + (f" — {qty}" if qty else "")
            + (f", цена {p['price_text']} за ед." if p.get("price_text") else "")
            + (f"\n   Берём то, что вы предложили: «{p['offer']}»" if p.get("offer") else ""))


def total(positions: list[dict]) -> float:
    return round(sum((p.get("price_rub") or 0) * (_num(p.get("qty")) or 1) for p in positions), 2)


# ---------- текст письма ----------

def letter(mode: str, internal: str, docs: list[dict], signature: str) -> dict:
    """{subject, before, after}: между before и after страница ставит строки позиций."""
    names = [d["name"] for d in docs if d.get("name")]
    ref = ", ".join(f"«{n}»" for n in names[:3])
    has_kp = any(d.get("kind") == "kp" for d in docs)
    if mode == "update":
        intro = (f"Готовы оформить заказ по выставленному вами счёту{' ' + ref if ref else ''}. Просим проверить, что он "
                 "актуален, и подтвердить цены, наличие и срок поставки по позициям:")
        ask = ("Если что-то изменилось, пожалуйста, пришлите обновлённый счёт. Если всё без изменений — подтвердите "
               "ответным письмом, что счёт действует, и до какой даты.")
    elif mode == "reissue":
        intro = (f"Готовы оформить заказ. Прежний счёт{' ' + ref if ref else ''} просим считать неактуальным и выставить "
                 "новый на следующие позиции:")
        ask = "Если цена, наличие или срок поставки изменились, пожалуйста, сообщите об этом до выставления счёта."
    else:
        intro = ((f"Готовы оформить заказ по вашему коммерческому предложению{' ' + ref if ref else ''}. " if has_kp else
                  "Готовы оформить заказ. ")
                 + "Просим подтвердить цены и наличие и выставить счёт на оплату на следующие позиции:")
        ask = "Если цена, наличие или срок поставки изменились, пожалуйста, сообщите об этом до выставления счёта."
    after = (f"\n\n{ask}\n\nВ счёте просим указать цену за единицу, итоговую сумму, НДС (либо отметку «Без НДС»), срок "
             "поставки и срок действия счёта. Доставку, если она оплачивается отдельно, — отдельной строкой.\n\n"
             "{реквизиты}Просим направить счёт в формате PDF ответным письмом, не меняя темы.\n\n" + signature + "\n")
    return {"subject": f"{MODES[mode]['subject']} {internal}", "before": f"Добрый день!\n\n{intro}\n\n", "after": after}


# ---------- кому писать ----------

# Слова, по которым поставщика не узнать: формы собственности, общие слова, имена файлов-снимков.
_COMMON = {"ооо", "оао", "зао", "пао", "компания", "группа", "group", "company", "торговый", "торговая", "сервер", "сервис",
           "поставка", "снабжение", "скриншот", "снимок", "экрана", "письмо", "info", "sales", "mail", "проект", "новый"}


def _words(text: str) -> set[str]:
    """Отличительные слова названия: «X-tON - Икстон» → {xton, икстон}; «serverflow.ru» → {serverflow}."""
    out = set()
    for w in re.split(r"[\s.,;:«»\"'()/|]+", str(text or "").lower().replace("ё", "е")):
        w = re.sub(r"[^0-9a-zа-я]", "", w)
        if len(w) >= 4 and w not in _COMMON and not w.isdigit():
            out.add(w)
    return out


def _addr_words(addr: str) -> set[str]:
    dom = mail_inbox._domain(addr)
    return set() if not dom or dom in mail_inbox.PUBLIC_DOMAINS else _words(".".join(dom.split(".")[:-1]))


def threads_of(client_id: str, internal: str) -> list[dict]:
    """Переписка конкурса — для выбора «кому»: адрес, на который ушёл запрос цен (0.55.4, пользователь 28.12.2026)."""
    init()
    reqs, inbox, done = supplier_threads._load(client_id, internal)
    out = []
    for t in supplier_threads._group(reqs, inbox).values():
        sent = [r for r in t["reqs"] if r["status"] == "sent"]
        froms = [m["from_addr"] for m in t["inbox"] if m["from_addr"]]
        asked = [a for r in sent if (r.get("kind") or "request") != "reply" for a in supplier_threads._addrs(r["to_addr"])]
        if not asked and not froms:
            continue
        # Прежние запросы уходили одним письмом на несколько адресов: из них — тот, с которого ответили.
        to = next((a for a in reversed(froms) if a in asked), None) or (asked[-1] if asked else froms[-1])
        s = supplier_threads._summary(t, done)
        out.append({"key": t["key"], "name": s["supplier_name"], "to": to, "supplier_id": s["supplier_id"],
                    "replied_from": froms[-1] if froms and froms[-1] != to else "", "answered": bool(froms),
                    "mailbox_id": sent[-1]["mailbox_id"] if sent else t["inbox"][-1]["mailbox_id"],
                    "mailbox_address": s["mailbox_address"], "last_at": s["last_at"],
                    "_inbox": {m["id"] for m in t["inbox"]},
                    "_names": {r["supplier_name"] for r in t["reqs"] if r.get("supplier_name")}, "_addrs": {*asked, *froms}})
    out.sort(key=lambda x: (not x["answered"], -(x["last_at"] or 0)))
    return out


def contact(client_id: str, base_id: str, internal: str, supplier: dict) -> dict:
    """Кому писать: {to, thread_key, supplier_id, how, threads}. По письму, из которого взята цена; по названию; по
    похожему названию или домену, если такая переписка одна (how = guess — страница просит проверить). Нет переписки —
    сохранённый адрес поставщика или отправитель письма. Не нашлось — закупщик выбирает переписку из списка."""
    ths = threads_of(client_id, internal)
    mails = [f["mail"] for f in supplier.get("files") or [] if f.get("mail")]
    ids = {m.get("inbox_id") for m in mails} - {None}
    want, words = pricelists._supplier_key(supplier["name"]), _words(supplier["name"])
    how, hits = "mail", [t for t in ths if ids & t["_inbox"]]
    if not hits:
        how, hits = "name", [t for t in ths if any(pricelists._supplier_key(n) == want for n in t["_names"])]
    if not hits and words:
        how = "guess"
        hits = [t for t in ths if words & set().union(*map(_words, t["_names"]), *map(_addr_words, t["_addrs"]))]
        hits = hits if len(hits) == 1 else []
    if hits:
        t = max(hits, key=lambda x: x["last_at"] or 0)
        return {"to": t["to"], "thread_key": t["key"], "supplier_id": t["supplier_id"], "how": how, "threads": ths}
    with db.connect() as con:
        for r in con.execute("SELECT * FROM supplier_emails WHERE client_id=? AND base_id=?", (client_id, base_id)):
            if pricelists._supplier_key(r["supplier_name"]) == want:
                return {"to": (supplier_threads._addrs(r["email"]) or [""])[0], "thread_key": "",
                        "supplier_id": r["supplier_id"], "how": "saved", "threads": ths}
    # Истории писем на этой копии сайта нет, а документ пришёл письмом — отправитель записан в папке конкурса.
    sender = next((m["from"] for m in reversed(mails) if mail.EMAIL_RE.match(str(m.get("from") or ""))), "")
    return {"to": sender, "thread_key": "", "supplier_id": "", "how": "sender" if sender else "", "threads": ths}


# ---------- чтение, статус ----------

def _rows(client_id: str, internal: str) -> list[dict]:
    init()
    with db.connect() as con:
        out = [dict(r) for r in con.execute("SELECT * FROM supplier_orders WHERE client_id=? AND internal=? "
                                            "ORDER BY id DESC", (client_id, internal))]
        for o in out:
            o["positions"] = json.loads(o["positions"] or "[]")
            o["events"] = [dict(e) for e in con.execute("SELECT * FROM supplier_order_events WHERE order_id=? "
                                                        "ORDER BY at, id", (o["id"],))]
    return out


def _one(client_id: str, internal: str, order_id: int) -> dict:
    o = next((x for x in _rows(client_id, internal) if x["id"] == int(order_id or 0)), None)
    if not o:
        raise OrderError("заказ не найден — обновите страницу")
    return o


def _event(order_id: int, kind: str, by: str = "", **f) -> None:
    row = {"order_id": order_id, "at": time.time(), "by": by, "kind": kind, **f}
    with db.connect() as con:
        con.execute(f"INSERT OR IGNORE INTO supplier_order_events ({', '.join(row)}) VALUES "
                    f"({', '.join('?' * len(row))})", tuple(row.values()))


def _active(o: dict) -> bool:
    """Заказ в силе: не отменён и хотя бы одна просьба ушла (или уходит сейчас)."""
    if o["cancelled_at"]:
        return False
    return any(e["kind"] == "ask" for e in o["events"]) or not o["events"]


def _view(o: dict) -> dict:
    asks = [e for e in o["events"] if e["kind"] == "ask"]
    ask = asks[-1] if asks else None
    after = [e for e in o["events"] if ask and e["at"] >= ask["at"]]
    got = next((e for e in reversed(after) if e["kind"] == "invoice"), None)
    replied = any(e["kind"] == "reply" for e in after)
    errors = [e for e in o["events"] if e["kind"] == "error"]
    if o["cancelled_at"]:
        code, text = "cancelled", "Заказ отменён"
    elif not ask and errors:
        code, text = "error", "Письмо не отправлено"
    elif not ask:
        stuck = time.time() - o["created_at"] > SENDING_STUCK
        code, text = ("error", "Отправка прервалась — проверьте «Отправленные»") if stuck else ("sending", "Отправляется…")
    elif o["planfix_task"]:
        code, text = "task", "Задача в ПланФиксе" + ("" if got or o["invoice_file"] else " · счёта ещё нет")
    elif got:
        code, text = "invoice", "Счёт получен"
    elif replied:
        code, text = "answered", ("Поставщик ответил, нового счёта нет" if ask["mode"] == "update" else
                                  "Поставщик ответил, счёта нет")
    else:
        code, text = "asked", "Заказ оформлен: " + MODES[ask["mode"]]["done"]
    return {**{k: o[k] for k in ("id", "supplier_key", "supplier_name", "inn", "thread_key", "to_addr", "positions",
                                 "source_file", "invoice_file", "planfix_task", "created_by", "created_at")},
            "sum": total(o["positions"]), "status": code, "status_text": text, "mode": ask["mode"] if ask else "",
            "active": _active(o), "waiting": code in ("asked", "sending"),
            "reply_files": [] if got else [p for e in after if e["kind"] == "reply" for p in json.loads(e["file"] or "[]")],
            "events": [event_text(e) for e in o["events"]]}


def sync(client, client_id: str, internal: str, folder: Path) -> None:
    """Ответы поставщиков на заказы: письма переписки, пришедшие после нашей просьбы."""
    rows = [o for o in _rows(client_id, internal) if _active(o) and any(e["kind"] == "ask" for e in o["events"])]
    if not rows:
        return
    reqs, inbox, _ = supplier_threads._load(client_id, internal)
    groups = supplier_threads._group(reqs, inbox)
    own = {o["id"]: {e["request_id"] for e in o["events"] if e["kind"] == "ask"} for o in rows}
    seen = {e["inbox_id"] for o in _rows(client_id, internal) for e in o["events"] if e["inbox_id"]}
    for key, t in groups.items():
        orders = [o for o in rows if o["thread_key"] == key]           # новые — первыми
        for m in t["inbox"]:
            if m["id"] in seen or m["status"] != "delivered":
                continue
            direct = next((o for o in orders if m.get("request_id") in own[o["id"]]), None)
            # Без прямой привязки — последний заказ, оформленный до письма (дата письма с запасом: часы отстают).
            o = direct or next((o for o in orders for e in o["events"] if e["kind"] == "ask"
                                and m["created_at"] > e["at"] and (m["received_at"] or 0) > e["at"] - 600), None)
            if not o:
                continue
            docs = [f for f in supplier_threads._saved_files(client, m)
                    if Path(f["name"]).suffix.lower() in pricelists.EXTENSIONS]
            # Счёт ищем до записи «ответил»: прервись чтение посередине — письмо разберётся в следующий раз.
            inv = next((f for f in docs if doc_kind(folder, f["path"], f["name"]) == "invoice"), None)
            _event(o["id"], "reply", inbox_id=m["id"], at=m["created_at"], by=m["from_addr"],
                   text=", ".join(f["name"] for f in docs)[:300],
                   file=json.dumps([f["path"] for f in docs], ensure_ascii=False))
            if inv:
                _event(o["id"], "invoice", inbox_id=m["id"], at=m["created_at"], by=m["from_addr"],
                       text=inv["name"], file=inv["path"])
                with db.connect() as con:
                    con.execute("UPDATE supplier_orders SET invoice_file=? WHERE id=?", (inv["path"], o["id"]))


def _invoice_prices(folder: Path, o: dict) -> dict | None:
    """Позиции счёта, разобранного как документ поставщика: {№: совпадение}. None — счёта нет или ещё не разобран."""
    e = next((f for f in pricelists.load(folder)["files"] if f.get("file") == o["invoice_file"]
              and f.get("status") == "done"), None) if o["invoice_file"] else None
    return {m["pos"]: m for m in e.get("matches") or []} if e else None


def _changes(folder: Path, o: dict) -> list[str]:
    """Чем счёт отличается от заказа по ценам."""
    found = _invoice_prices(folder, o)
    if found is None:
        return []
    out = []
    for p in o["positions"]:
        m = found.get(p["n"])
        if not m:
            out.append(f"№ {p['n']}: не найдена в счёте")
        elif m.get("price_rub") and p.get("price_rub") and abs(m["price_rub"] - p["price_rub"]) > 0.01 * p["price_rub"]:
            out.append(f"№ {p['n']}: в заказе {_fmt(p['price_rub'])} руб., в счёте {_fmt(m['price_rub'])} руб.")
    return out


def listing(client, client_id: str, internal: str, folder: Path) -> list[dict]:
    sync(client, client_id, internal, folder)
    out = []
    for o in _rows(client_id, internal):
        v = _view(o)
        v["changes"] = _changes(folder, o) if v["active"] else []
        out.append(v)
    return out


# ---------- оформить ----------

def draft(*, client_id: str, base_id: str, internal: str, folder: Path, table: dict, key: str, owner: str,
          user: dict | None, file: str = "") -> dict:
    sup = next((s for s in table["suppliers"] if s["key"] == key), None)
    if not sup:
        raise OrderError("поставщик не найден — обновите страницу")
    pos = supplier_offers(table, key, file=file)
    if not pos:
        raise OrderError("у поставщика нет ни одной цены")
    used = {p["file_id"] for p in pos}
    docs = [{"id": f["id"], "name": f["name"] or "", "kind": doc_kind(folder, f.get("file") or "", f.get("name") or "",
             str(f["id"]).startswith("manual-"))} for f in sup["files"] if f["id"] in used]
    who = contact(client_id, base_id, internal, sup)
    boxes = mail.list_boxes(owner)
    th = next((t for t in who["threads"] if t["key"] == who["thread_key"]), {})
    box = (next((b for b in boxes if b["id"] == th.get("mailbox_id")), None) or next((b for b in boxes if b["is_default"]), None)
           or (boxes[0] if boxes else None))
    signature = supplier_requests.default_signature(box, user)
    kinds = {d["kind"] for d in docs}
    ref = [d for d in docs if d["kind"] in ("invoice", "kp")]
    inv = [d for d in docs if d["kind"] == "invoice"]
    return {"supplier": {"key": key, "name": sup["name"], "inn": sup.get("inn") or ""}, "positions": pos, "docs": docs,
            "to": who["to"], "how": who["how"], "thread_key": who["thread_key"],
            "threads": [{k: v for k, v in t.items() if not k.startswith("_")} for t in who["threads"]],
            "mode": "update" if kinds == {"invoice"} else "new",
            "letters": {m: letter(m, internal, inv if m != "new" else [d for d in ref if d["kind"] == "kp"], signature)
                        for m in MODES},
            "modes": {m: v["title"] for m, v in MODES.items()},
            "boxes": [{"id": b["id"], "address": b["address"]} for b in boxes], "box_id": box["id"] if box else None}


def _pick(table: dict, key: str, wanted: list[dict]) -> list[dict]:
    """Позиции заказа: цены — из таблицы сайта (не со страницы), количество — как ввёл закупщик."""
    prefer = {str((w or {}).get("n")): str((w or {}).get("file_id") or "") for w in wanted}
    have = {p["n"]: p for p in supplier_offers(table, key, prefer)}
    out = []
    for w in wanted:
        p = have.get(str((w or {}).get("n")))
        if not p:
            raise OrderError(f"позиция № {(w or {}).get('n')}: цены этого поставщика уже нет — обновите страницу")
        qty = w.get("qty")
        if qty not in (None, "") and not _num(qty):
            raise OrderError(f"позиция № {p['n']}: количество — положительное число")
        out.append({**{k: p[k] for k in ("n", "name", "brand", "unit", "price_rub", "price_text", "vat", "file", "offer")},
                    "qty": qty if qty not in (None, "") else p["qty"]})
    if not out:
        raise OrderError("не выбрано ни одной позиции")
    return out


def _send(client, *, owner: str, user: dict | None, o: dict, to: str, subject: str, body: str,
          box_id: int, requisites: tuple | None, thread_key: str, supplier_id: str) -> int:
    """Письмо поставщику; возвращает id в журнале писем. Не ушло — OrderError."""
    att = [requisites] if requisites else []
    if thread_key:
        r = supplier_threads.reply(client, owner=owner, client_id=o["client_id"], internal=o["internal"],
                                   key=thread_key, to=to, body=body, box_id=box_id, attachments=att)
    else:
        r = supplier_requests.send(owner=owner, user=user, client_id=o["client_id"], base_id=o["base_id"],
                                   record_id=o["record_id"], internal=o["internal"], folder=o["folder"], box_id=box_id,
                                   letters=[{"key": "order", "supplier_id": supplier_id, "supplier_name": o["supplier_name"],
                                             "to": to, "subject": subject, "body": body,
                                             "positions": [p["n"] for p in o["positions"]],
                                             "with_requisites": bool(att)}],
                                   positions=o["positions"], with_xlsx=False, extra_attachments=att)[0]
    if not r["ok"]:
        raise OrderError(r["error"] or "почтовый сервер не принял письмо")
    return r["id"]


def _check_letter(mode: str, to: str, subject: str, body: str) -> str:
    if mode not in MODES:
        raise OrderError("не выбрано, о чём просить поставщика")
    addrs = supplier_requests.parse_addresses(to)
    if len(addrs) != 1:
        raise OrderError("укажите один адрес поставщика: счёт должен прийти один")
    if not str(subject or "").strip() or not str(body or "").strip():
        raise OrderError("пустая тема или текст письма")
    if "{реквизиты}" in body:
        raise OrderError("текст письма не собран — обновите страницу")
    return addrs[0]


def create(client, *, base_id: str, record_id: int, internal: str, folder_name: str, folder: Path, table: dict, key: str,
           wanted: list[dict], mode: str, to: str, subject: str, body: str, box_id: int, requisites: tuple | None,
           owner: str, user: dict | None, by: str, repeat: bool = False,
           thread_key: str | None = None) -> int:
    init()
    addr = _check_letter(mode, to, subject, body)
    sup = next((s for s in table["suppliers"] if s["key"] == key), None)
    if not sup:
        raise OrderError("поставщик не найден — обновите страницу")
    pos = _pick(table, key, wanted)
    mail._row(owner, box_id)                       # ящик свой — до записи заказа
    who = contact(client.id, base_id, internal, sup)
    # Переписку выбрал закупщик («» — новое письмо); продолжить её можно только с того же ящика.
    chosen = who["thread_key"] if thread_key is None else thread_key
    th = next((t for t in who["threads"] if t["key"] == chosen), None)
    if chosen and not th:
        raise OrderError("переписка не найдена — обновите страницу")
    thread = chosen if th and th["mailbox_id"] == box_id else ""
    # Просим подтвердить уже выставленный счёт — он и есть счёт заказа, пока не пришлют другой.
    names = {p["file"] for p in pos}
    inv = [f["file"] for f in sup["files"] if mode == "update" and f.get("file") and f.get("name") in names
           and doc_kind(folder, f["file"], f["name"]) == "invoice"]
    old_invoice = inv[0] if len(inv) == 1 else ""
    now = time.time()
    con = db.connect()
    try:
        con.execute("BEGIN IMMEDIATE")             # проверка «уже заказано» и запись — одним шагом
        busy: dict[str, str] = {}
        for r in con.execute("SELECT o.*, (SELECT COUNT(*) FROM supplier_order_events e WHERE e.order_id=o.id AND "
                             "e.kind='ask') AS asks, (SELECT COUNT(*) FROM supplier_order_events e WHERE "
                             "e.order_id=o.id) AS n FROM supplier_orders o WHERE client_id=? AND internal=? AND "
                             "cancelled_at IS NULL", (client.id, internal)):
            if r["asks"] or not r["n"]:
                for p in json.loads(r["positions"]):
                    busy[p["n"]] = r["supplier_name"]
        dup = [p["n"] for p in pos if p["n"] in busy]
        if dup and not repeat:
            raise OrderError("уже заказаны: " + ", ".join(f"№ {n} ({busy[n]})" for n in dup)
                             + ". Отметьте «заказать повторно» или отмените прежний заказ")
        cur = con.execute(
            "INSERT INTO supplier_orders (client_id, base_id, record_id, internal, folder, supplier_key, supplier_name, "
            "inn, to_addr, positions, source_file, invoice_file, created_by, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (client.id, base_id, record_id, internal, folder_name, key, sup["name"], sup.get("inn") or "", addr,
             json.dumps(pos, ensure_ascii=False), ", ".join(dict.fromkeys(p["file"] for p in pos))[:500], old_invoice, by, now))
        oid = cur.lastrowid
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()
    o = _one(client.id, internal, oid)
    _ask(client, o, owner=owner, user=user, by=by, mode=mode, to=addr, subject=subject, body=body, box_id=box_id,
         requisites=requisites, thread=thread,
         supplier_id=th["supplier_id"] if th else who["supplier_id"] if thread_key is None else "")
    return oid


def _ask(client, o, *, owner, user, by, mode, to, subject, body, box_id, requisites, thread, supplier_id="") -> None:
    try:
        rid = _send(client, owner=owner, user=user, o=o, supplier_id=supplier_id, to=to, subject=subject, body=body, box_id=box_id,
                    requisites=requisites, thread_key=thread)
    except (OrderError, mail.MailError, supplier_requests.RequestError, supplier_threads.ThreadError) as exc:
        _event(o["id"], "error", by, mode=mode, text=str(exc)[:400])
        raise OrderError(f"письмо не отправлено: {exc}") from None
    with db.connect() as con:
        r = dict(con.execute("SELECT * FROM mail_requests WHERE id=?", (rid,)).fetchone())
        # Просили новый счёт — прежний больше не прикладывать к задаче.
        con.execute("UPDATE supplier_orders SET thread_key=?, to_addr=?, invoice_file=CASE WHEN ? THEN '' ELSE "
                    "invoice_file END WHERE id=?", (supplier_threads.request_key(r), to, mode == "reissue", o["id"]))
    _event(o["id"], "ask", by, mode=mode, request_id=rid, at=r["sent_at"] or time.time(), text=to)


def again_draft(*, client_id: str, internal: str, order_id: int, mode: str, owner: str, user: dict | None) -> dict:
    """Повторная просьба по тому же заказу: обновить счёт / выставить новый."""
    o = _one(client_id, internal, order_id)
    boxes = mail.list_boxes(owner)
    reqs, inbox, _ = supplier_threads._load(client_id, internal)
    t = supplier_threads._group(reqs, inbox).get(o["thread_key"]) or {"reqs": []}
    last = next((r["mailbox_id"] for r in reversed(t["reqs"]) if r["status"] == "sent"), None)
    box = next((b for b in boxes if b["id"] == last), None) or next((b for b in boxes if b["is_default"]), None) \
        or (boxes[0] if boxes else None)
    docs = [{"name": Path(o["invoice_file"]).name, "kind": "invoice"}] if o["invoice_file"] else []
    sign = supplier_requests.default_signature(box, user)
    return {"supplier": {"key": o["supplier_key"], "name": o["supplier_name"], "inn": o["inn"]},
            "positions": o["positions"], "docs": docs, "to": o["to_addr"], "mode": mode if mode in MODES else "update",
            "in_thread": any(b["id"] == last for b in boxes), "thread_note": "",
            "letters": {m: letter(m, internal, docs, sign) for m in MODES},
            "modes": {m: v["title"] for m, v in MODES.items()},
            "boxes": [{"id": b["id"], "address": b["address"]} for b in boxes], "box_id": box["id"] if box else None}


def again(client, *, internal: str, order_id: int, mode: str, to: str, subject: str, body: str, box_id: int,
          requisites: tuple | None, owner: str, user: dict | None, by: str) -> None:
    addr = _check_letter(mode, to, subject, body)
    o = _one(client.id, internal, order_id)
    if o["cancelled_at"]:
        raise OrderError("заказ отменён")
    mail._row(owner, box_id)
    reqs, inbox, _ = supplier_threads._load(client.id, internal)
    t = supplier_threads._group(reqs, inbox).get(o["thread_key"])
    last = next((r["mailbox_id"] for r in reversed((t or {}).get("reqs") or []) if r["status"] == "sent"), None)
    _ask(client, o, owner=owner, user=user, by=by, mode=mode, to=addr, subject=subject, body=body, box_id=box_id,
         requisites=requisites, thread=o["thread_key"] if last == box_id else "",
         supplier_id=o["thread_key"][1:] if o["thread_key"].startswith("s") else "")


def set_invoice(client_id: str, internal: str, order_id: int, path: str, by: str) -> None:
    """«Это счёт»: сайт не узнал счёт среди вложений ответа — указал закупщик. Только файлы ответов на этот заказ."""
    o = _one(client_id, internal, order_id)
    e = next((e for e in reversed(o["events"]) if e["kind"] == "reply" and path in json.loads(e["file"] or "[]")), None)
    if not e:
        raise OrderError("файл не найден среди ответов на этот заказ")
    with db.connect() as con:
        con.execute("UPDATE supplier_orders SET invoice_file=? WHERE id=?", (path, o["id"]))
    _event(o["id"], "invoice", by, text=Path(path).name, file=path)


def cancel(client_id: str, internal: str, order_id: int, by: str) -> None:
    """Отмена — пометка на сайте. Поставщику письмо не уходит, задача в ПланФиксе не меняется."""
    o = _one(client_id, internal, order_id)
    if o["cancelled_at"]:
        return
    with db.connect() as con:
        con.execute("UPDATE supplier_orders SET cancelled_at=? WHERE id=?", (time.time(), o["id"]))
    _event(o["id"], "cancel", by)


# ---------- задача для ПланФикса ----------

def _short(name: str) -> str:
    n = re.sub(r"\b(ООО|АО|ПАО|ЗАО|ОАО|ИП|НПО|ТД)\b", "", str(name or ""))
    return " ".join(re.sub(r"[«»\"']", "", n).split()) or str(name or "")


def task_name(o: dict) -> str:
    """Как называют закупщики: «nevareactiv п.53 Колбы мерные 150 мл - 4 шт.»."""
    pos = o["positions"]
    head = f"{_short(o['supplier_name'])} п.{', '.join(p['n'] for p in pos)}"
    if len(pos) > 1:
        return f"{head} - {len(pos)} поз."[:250]
    p = pos[0]
    qty = " ".join(str(x) for x in (p.get("qty"), p.get("unit")) if x not in (None, ""))
    return f"{head} {(p.get('brand') or p['name'])[:120]}" + (f" - {qty}" if qty else "")


def task_table(o: dict) -> str:
    """Таблица товара (HTML): вставляется в описание задачи под «Товар»."""
    esc = lambda v: html.escape(str(v if v is not None else ""))
    head = ("№", "Наименование", "Ед. изм.", "Кол-во", "Цена за ед., ₽", "Сумма, ₽", "НДС", "Комментарий")
    rows = []
    for p in o["positions"]:
        q = _num(p.get("qty")) or 1
        rows.append((p["n"], p["name"], p.get("unit"), p.get("qty"), _fmt(p["price_rub"]), _fmt(p["price_rub"] * q),
                     p.get("vat"), "Поставщик предлагает: " + p["offer"] if p.get("offer") else p.get("brand")))
    td = lambda cells, tag: "<tr>" + "".join(f"<{tag}>{esc(c)}</{tag}>" for c in cells) + "</tr>"
    return "<table border=\"1\"><tbody>" + td(head, "th") + "".join(td(r, "td") for r in rows) + "</tbody></table>"


def task_draft(client_id: str, internal: str, order_id: int, folder: Path) -> dict:
    from . import planfix
    o = _one(client_id, internal, order_id)
    changes = _changes(folder, o)
    # Платить будут по счёту: где цена в нём другая — в задачу идёт она.
    for p in o["positions"]:
        m = (_invoice_prices(folder, o) or {}).get(p["n"])
        if m and m.get("price_rub"):
            p["price_rub"] = m["price_rub"]
    v = _view(o)
    inn = o["inn"] if re.fullmatch(r"\d{10}|\d{12}", o["inn"] or "") else ""
    last = datetime.fromtimestamp(o["created_at"], tz=supplier_threads.MSK).strftime("%d.%m.%Y")
    return {"id": o["id"], "name": task_name(o), "table": task_table(o), "sum": v["sum"], "inn": inn,
            "supplier": o["supplier_name"], "email": o["to_addr"], "invoice_file": o["invoice_file"],
            "invoice_name": Path(o["invoice_file"]).name if o["invoice_file"] else "",
            "history": [f"Заказ оформлен {last}"] + [event_text(e) for e in o["events"]],
            "fields": planfix.ORDER_CHOICES, "task": o["planfix_task"], "status": v["status"], "changes": changes}


def event_text(e: dict) -> str:
    when = datetime.fromtimestamp(e["at"], tz=supplier_threads.MSK).strftime("%d.%m.%Y %H:%M")
    what = {"ask": MODES.get(e["mode"], {}).get("done", "письмо") + (f" → {e['text']}" if e["text"] else ""),
            "error": "письмо не отправлено: " + e["text"], "reply": f"поставщик ответил ({e['by']})",
            "invoice": "получен счёт: " + e["text"], "planfix": "создана задача в ПланФиксе № " + e["text"],
            "cancel": "заказ отменён"}.get(e["kind"], e["kind"])
    return f"{when} — {what}"


def planfix_begin(client_id: str, internal: str, order_id: int) -> dict:
    """Занять заказ под создание задачи: второе нажатие (или второй сотрудник) вторую задачу не создаст."""
    o = _one(client_id, internal, order_id)
    if o["planfix_task"]:
        raise OrderError(f"задача уже создана: № {o['planfix_task']}")
    if not _active(o):
        raise OrderError("заказ отменён или письмо не отправлено")
    with db.connect() as con:
        n = con.execute("UPDATE supplier_orders SET planfix_busy=? WHERE id=? AND planfix_task IS NULL AND "
                        "(planfix_busy IS NULL OR planfix_busy<?)", (time.time(), o["id"], time.time() - 180)).rowcount
    if not n:
        raise OrderError("задача уже создаётся — подождите минуту и обновите страницу")
    return o


def planfix_end(order_id: int, task: int | None, by: str) -> None:
    with db.connect() as con:
        con.execute("UPDATE supplier_orders SET planfix_busy=NULL, planfix_task=COALESCE(?, planfix_task) WHERE id=?",
                    (task, order_id))
    if task:
        _event(order_id, "planfix", by, text=str(task))


def link_task(client_id: str, internal: str, order_id: int, text: str, by: str) -> int:
    """Задачу создали в ПланФиксе вручную — запомнить её номер (или ссылку …/task/95300)."""
    m = re.search(r"(?:task/)?(\d{2,9})\s*/?\s*$", str(text or "").strip())
    if not m:
        raise OrderError("вставьте ссылку на задачу ПланФикса или её номер")
    o = _one(client_id, internal, order_id)
    if o["planfix_task"]:
        raise OrderError(f"задача уже указана: № {o['planfix_task']}")
    planfix_end(o["id"], int(m.group(1)), by)
    return int(m.group(1))

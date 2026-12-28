"""
База счетов (0.56.0): одна таблица на все конкурсы — счёт, конкурс, поставщик, сумма, оплата, статус.

Пользователь 28.12.2026: «есть ли база счетов, их статус и к какому конкурсу они относятся… по счетам будем
отслеживать готовность»; «завести базу данных счетов»; «сделай вкладку со счетами» (на сайте, а не в NocoDB).

Строки (`invoices` в app.db) берутся из двух мест и сводятся (`merge_planfix`, `merge_site`):
  - ПланФикс — задачи «# заказ» (шаблон 212): конкурс (проект), поставщик, номер счёта, стоимость, оплачено, этап.
    Хозяин этих данных — ПланФикс: на сайте они не правятся. Загружаются задачи за DAYS дней и все незавершённые;
  - сайт — счета среди документов поставщиков (письма, загрузки): по имени файла или тексту. Задачи ещё нет — «новый»;
  - вручную — покупки без счёта и без задачи.
Один и тот же счёт из письма и из задачи — одна строка: по заказу сайта (app/orders.py) или по конкурсу и номеру.

Оплата — отдельно от статуса: поле «Оплачено» в ПланФиксе стали заполнять недавно, и у прежних завершённых заказов
там 0. Этап уже после оплаты, а «Оплачено» пусто — «не отмечена», а не долг.
"""
from __future__ import annotations

import io
import json
import re
import time
from datetime import date
from pathlib import Path

from . import db, orders, pricelists
from .tenders import FolderError, client_root, list_folders, norm_number

DAYS = 180                   # за сколько дней загружать завершённые заказы ПланФикса и документы сайта
TTL = 600                    # секунд: чаще ПланФикс не опрашивается (кнопка «Обновить» — сразу)

SCHEMA = """
CREATE TABLE IF NOT EXISTS invoices (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id      TEXT NOT NULL,
    internal       TEXT NOT NULL DEFAULT '',     -- конкурс (К954) или название проекта ПланФикса без номера
    folder         TEXT NOT NULL DEFAULT '',     -- папка конкурса: в ней file
    supplier       TEXT NOT NULL DEFAULT '',
    number         TEXT NOT NULL DEFAULT '',
    inv_date       TEXT NOT NULL DEFAULT '',     -- ГГГГ-ММ-ДД
    positions      TEXT NOT NULL DEFAULT '',
    amount         REAL,
    paid           REAL,
    status         TEXT NOT NULL DEFAULT 'new',  -- STATUSES; у строк с задачей — по этапу ПланФикса
    file           TEXT NOT NULL DEFAULT '',
    source         TEXT NOT NULL DEFAULT 'site', -- site / planfix / manual
    title          TEXT NOT NULL DEFAULT '',     -- название задачи
    planfix_task   INTEGER,
    stage          TEXT NOT NULL DEFAULT '',     -- этап ПланФикса, как там
    written_sum    REAL,                         -- сумма, вписанная в поле «Номер счёта»
    note           TEXT NOT NULL DEFAULT '',
    at             REAL NOT NULL,                -- когда появился счёт / создана задача
    updated_by     TEXT NOT NULL DEFAULT '',
    updated_at     REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS invoices_task ON invoices (client_id, planfix_task) WHERE planfix_task IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS invoices_file ON invoices (client_id, folder, file) WHERE file != '';
CREATE TABLE IF NOT EXISTS invoices_state (
    client_id TEXT PRIMARY KEY, synced_at REAL, error TEXT NOT NULL DEFAULT ''
);
"""

STATUSES = {"new": "новый счёт", "draft": "оформляется", "topay": "на оплате", "way": "в пути", "stock": "на складе",
            "issue": "вопрос", "closed": "закрыт", "cancelled": "отменён", "skip": "не оплачиваем"}
OUT = ("cancelled", "skip")                      # в счёт готовности не идут
DONE = ("stock", "closed")
# Этапы процесса «# заказ» (id статусов ПланФикса, 28.12.2026). Нет в списке — «оформляется», этап виден рядом.
STAGES = {**dict.fromkeys((131, 132, 105, 201), "topay"),
          **dict.fromkeys((133, 134, 135, 136, 137, 147, 190, 191, 192, 199, 170, 171, 175), "way"),
          **dict.fromkeys((138, 139, 206, 3, 6), "stock"), **dict.fromkeys((113, 173, 182, 183, 207), "issue"),
          **dict.fromkeys((5, 7), "cancelled")}
ACTIVE_STAGES = [1, 2, 4, 105, 113, 129, 130, 131, 132, 133, 134, 135, 136, 137, 138, 139, 147, 149, 170, 171, 173, 175,
                 182, 183, 190, 191, 192, 199, 201, 206, 207]
MONTHS = ("январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август", "сентябр", "октябр", "ноябр", "декабр")
_NUM = re.compile(r"(?:сч[её]т\w*|invoice)?[\s\-]*(?:на\s+оплату|с\s+авансом|оферта|договор)?\s*(?:№|N\b|#|no\.?)?\s*"
                  r"([0-9A-Za-zА-Яа-яЁё][0-9A-Za-zА-Яа-яЁё/\-_.]*)\s*(?=от\b|$|\s)", re.I)
_DOC_NUM = re.compile(r"сч[её]т[\w\s\-]{0,25}?(?:№|N\b|#)\s*([0-9A-Za-zА-Яа-яЁё][0-9A-Za-zА-Яа-яЁё/\-_.]*)", re.I)
_DATE = re.compile(r"(\d{1,2})[.\s]+(\d{1,2}|[а-яё]+)[.\s]+(\d{4}|\d{2})(?!\d)", re.I)
_MONEY = r"(\d{1,3}(?:[\s\u00a0'.]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)(?!\d)"
_SUM = re.compile(r"на\s+сумму\s*:?\s*" + _MONEY, re.I)
_TOTAL = [re.compile(p + r"[^0-9\n]{0,30}" + _MONEY, re.I) for p in
          (r"(?:всего|итого|сумма)?\s*к\s+оплате", r"всего\s+наименований[^\n]{0,30}?на\s+сумму",
           r"итого\s+с\s+ндс", r"всего\s+с\s+ндс")]
_inited = False
_docs_cache: dict[str, tuple[float, list[dict]]] = {}


class InvoiceError(ValueError):
    pass


def init() -> None:
    global _inited
    if _inited:
        return
    orders.init()
    with db.connect() as con:
        con.executescript(SCHEMA)
    _inited = True


# ---------- разбор номера, даты, суммы ----------

def money(text) -> float | None:
    t = re.sub(r"[\s\u00a0']", "", str(text or ""))
    if re.fullmatch(r"\d{1,3}(\.\d{3})+(,\d{1,2})?", t):          # 1.234.567,80
        t = t.replace(".", "")
    try:
        v = float(t.replace(",", "."))
    except ValueError:
        return None
    return round(v, 2) if v > 0 else None


def iso_date(text: str) -> str:
    for m in _DATE.finditer(str(text or "")):
        d, mon, y = m.groups()
        if mon.isdigit():
            n = int(mon)
        else:
            low = mon.lower()
            n = next((i + 1 for i, x in enumerate(MONTHS) if low.startswith(x) and (x != "ма" or low in ("мая", "май"))), 0)
        try:
            return date(int(y) + (2000 if len(y) == 2 else 0), n, int(d)).isoformat()
        except ValueError:
            continue
    return ""


def parse_number(text: str) -> tuple[str, str, float | None]:
    """«Счет № УТ-8876 от 10 декабря 2026 на сумму 243 556,45» → («УТ-8876», «2026-12-10», 243556.45)."""
    t = " ".join(str(text or "").split())
    m = _NUM.match(t)
    num = m.group(1).strip(".-_/") if m else ""
    if not re.search(r"\d", num):
        num = ""
    s = _SUM.search(t)
    rest = t[m.end(1):] if num else t
    return num[:60], iso_date(rest), money(s.group(1)) if s else None


def invoice_head(name: str, lines: list[str]) -> dict | None:
    """Счёт ли это и его номер, дата, сумма — по тексту документа. None — не счёт (КП, прайс, письмо)."""
    head = "\n".join(lines[:60])
    by_name = orders._INVOICE_NAME.search(name or "") and not orders._KP_NAME.search(name or "")
    inv, kp = orders._INVOICE_TEXT.search(head), orders._KP_TEXT.search(head)
    if not by_name and (not inv or (kp and kp.start() < inv.start())):
        return None
    m = _DOC_NUM.search(head)
    num = m.group(1).strip(".-_/") if m and re.search(r"\d", m.group(1)) else ""
    full = "\n".join(lines)
    total = next((v for rx in _TOTAL for x in rx.finditer(full) if (v := money(x.group(1))) and v >= 1), None)
    n2, d2, s2 = from_filename(name)
    return {"number": (num or n2)[:60], "date": iso_date(head[m.end():m.end() + 60]) if m else d2, "total": total or s2}


def from_filename(name: str) -> tuple[str, str, float | None]:
    stem = Path(name or "").stem.replace("_", " ")
    m = _DOC_NUM.search(stem)
    num = m.group(1).strip(".-_/") if m and re.search(r"\d", m.group(1)) else ""
    s = _SUM.search(stem)
    return num[:60], iso_date(stem[m.end():] if m else stem), money(s.group(1)) if s else None


def num_key(num: str) -> str:
    """«УТ-8876» и «yT 8876» → один ключ: без знаков, похожие буквы — латиницей."""
    t = re.sub(r"[^0-9a-zа-яё]", "", str(num or "").lower())
    return t.translate(str.maketrans("авекмнорстух", "abekmhopctyx"))


def positions_of(title: str) -> str:
    """Номера позиций из названия задачи: «redut п.10, п.25, п.23 …» → «10, 25, 23»."""
    out = []
    for m in re.finditer(r"(?<![а-яёa-z])пп?\s*[.,]\s*((?:\d{1,4}(?:-\d{1,3})?\s*,\s*)*\d{1,4}(?:-\d{1,3})?)(?![\d.])", title or "", re.I):
        out += re.split(r"\s*,\s*", m.group(1).strip())
    return ", ".join(dict.fromkeys(out))


# ---------- ПланФикс ----------

def due(client_id: str) -> bool:
    init()
    with db.connect() as con:
        r = con.execute("SELECT synced_at FROM invoices_state WHERE client_id=?", (client_id,)).fetchone()
    return not r or time.time() - (r["synced_at"] or 0) > TTL


def set_state(client_id: str, error: str) -> None:
    with db.connect() as con:
        con.execute("INSERT INTO invoices_state (client_id, synced_at, error) VALUES (?,?,?) ON CONFLICT (client_id) DO "
                    "UPDATE SET error=excluded.error, synced_at=CASE WHEN excluded.error='' THEN excluded.synced_at ELSE "
                    "invoices_state.synced_at END", (client_id, time.time() if not error else None, error[:400]))


def _same(row: dict, internal: str, number: str, supplier: str, amount, inv_date: str = "") -> bool:
    """Тот же счёт: конкурс и номер совпали, и (номер длинный, или та же сумма, или похож поставщик). Поставщик тот же —
    хватает номера без буквенной приставки («НФ-2274» и «2274»), а если у одного из счетов номера нет — той же даты
    (0.56.1; строка ПланФикса и файл: два файла без номера за один день — это могут быть разные счета)."""
    if row["internal"] != internal:
        return False
    a, b = num_key(row["number"]), num_key(number)
    who = bool(orders._words(row["supplier"]) & orders._words(supplier))
    if a and b:
        if a == b:
            return len(b) >= 5 or who or bool(amount and row["amount"] and abs(amount - row["amount"]) < 1)
        long, short = (a, b) if len(a) > len(b) else (b, a)
        return who and len(short) >= 3 and long.endswith(short) and long[:-len(short)].isalpha()
    return who and bool(inv_date) and row["inv_date"] == inv_date


def _copy_key(rel: str) -> str:
    """Имя файла без « (2)» — тот же файл, присланный ещё раз."""
    return re.sub(r"\s*\(\d+\)$", "", Path(rel or "").stem).strip().lower()


def _copy(row: dict, d: dict) -> bool:
    """Тот же файл прислали повторно: конкурс, поставщик, дата, позиции и имя файла совпали."""
    return bool(row["file"]) and row["internal"] == d["internal"] and row["inv_date"] == d["inv_date"] and (
        row["positions"] == d["positions"] and _copy_key(row["file"]) == _copy_key(d["file"])
        and pricelists._supplier_key(row["supplier"]) == pricelists._supplier_key(d["supplier"]))


def tidy(client_id: str) -> None:
    """Свести строки, появившиеся до 0.56.1 или до задачи: файл из письма → к строке его заказа, повторный файл → прочь.
    Трогаются только нетронутые «новые» строки сайта; подходит больше одного заказа — остаётся как есть."""
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        rows = _all(con, client_id)
        gone = set()
        for r in rows:
            if r["source"] != "site" or r["status"] != "new" or r["planfix_task"] or r["note"] or r["updated_by"]:
                continue
            first = next((x for x in rows if x["id"] < r["id"] and x["id"] not in gone and x["source"] == "site"
                          and _copy(x, r)), None)
            hits = [x for x in rows if x["planfix_task"] and x["status"] != "cancelled"
                    and _same(x, r["internal"], r["number"], r["supplier"], r["amount"], r["inv_date"])]
            if first or len(hits) == 1:
                con.execute("DELETE FROM invoices WHERE id=?", (r["id"],))
                gone.add(r["id"])
                if not first and not hits[0]["file"]:
                    hits[0].update(file=r["file"], folder=r["folder"])
                    _update(con, hits[0]["id"], file=r["file"], folder=r["folder"],
                            positions=hits[0]["positions"] or r["positions"], amount=hits[0]["amount"] or r["amount"])


def _all(con, client_id: str) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM invoices WHERE client_id=? ORDER BY id", (client_id,))]


def _insert(con, **f) -> int:
    f.setdefault("updated_at", time.time())
    return con.execute(f"INSERT INTO invoices ({', '.join(f)}) VALUES ({', '.join('?' * len(f))})", tuple(f.values())).lastrowid


def _update(con, row_id: int, **f) -> None:
    con.execute(f"UPDATE invoices SET {', '.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), row_id))


def merge_planfix(client_id: str, tasks: list[dict], folders: dict[str, str]) -> None:
    """tasks — planfix.order_tasks: полный список за DAYS дней и всех незавершённых."""
    init()
    now = time.time()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        rows = _all(con, client_id)
        by_task = {r["planfix_task"]: r for r in rows if r["planfix_task"]}
        by_file = {(r["folder"], r["file"]): r for r in rows if r["file"]}
        file_of = {o["planfix_task"]: (o["folder"], o["invoice_file"]) for o in con.execute(
            "SELECT planfix_task, folder, invoice_file FROM supplier_orders WHERE client_id=? AND planfix_task IS NOT NULL "
            "AND invoice_file!=''", (client_id,))}
        for t in tasks:
            num, d, written = parse_number(t["number"])
            internal = norm_number(t["project"]) or t["project"][:80]
            f = {"internal": internal, "supplier": t["supplier"], "number": num, "inv_date": d,
                 "amount": t["amount"] or written, "paid": t["paid"], "written_sum": written, "title": t["name"][:300],
                 "status": STAGES.get(t["status_id"], "draft"), "stage": t["status"], "updated_at": now}
            row = by_task.get(t["id"])
            if row is None:
                free = [r for r in rows if not r["planfix_task"]]
                row = by_file.get(file_of.get(t["id"])) if file_of.get(t["id"]) else None
                if row is None or row["planfix_task"]:
                    hits = [r for r in free if _same(r, internal, num, t["supplier"], f["amount"], d)]
                    row = hits[0] if len(hits) == 1 else None
                f["planfix_task"] = t["id"]
            if row is None:
                f.update(client_id=client_id, folder=folders.get(internal, ""), source="planfix", at=t["at"],
                         positions=positions_of(t["name"]))
                f["id"] = _insert(con, **f)
                rows.append({"file": "", **f})
                continue
            if row["status"] == "closed" and f["status"] == "stock":
                f["status"] = "closed"                             # «закрыт» поставил закупщик
            f["positions"] = row["positions"] or positions_of(t["name"])
            if not num:                                            # номер в задаче не вписан — остаётся из файла счёта
                f["number"], f["inv_date"] = row["number"], row["inv_date"]
            f["folder"] = row["folder"] or folders.get(internal, "")
            _update(con, row["id"], **f)
            row.update(f)
        # Незавершённая задача пропала из полного списка — её удалили в ПланФиксе.
        have = {t["id"] for t in tasks}
        for r in rows:
            if r.get("planfix_task") and r["planfix_task"] not in have and r["status"] not in (*DONE, *OUT):
                _update(con, r["id"], status="cancelled", stage="задачи больше нет в ПланФиксе", updated_at=now)


# ---------- документы сайта ----------

def site_docs(client) -> list[dict]:
    """Счета среди документов поставщиков всех папок конкурсов."""
    try:
        root = client_root(client)
    except FolderError:
        return []
    own = pricelists.own_entities(client.id)
    out = []
    for fo in list_folders(client):
        base = root / fo["name"]
        path = pricelists.store_path(base)
        try:
            stamp = path.stat().st_mtime
        except OSError:
            continue
        hit = _docs_cache.get(str(path))
        if not hit or hit[0] != stamp:
            hit = (stamp, [d for e in pricelists.load(base)["files"] if (d := _site_doc(e, own))])
            _docs_cache[str(path)] = hit
        out += [{**d, "folder": fo["name"], "internal": fo["number"] or fo["name"][:80]} for d in hit[1]]
    return [d for d in out if d["at"] > time.time() - DAYS * 86400]


def _site_doc(e: dict, own: list) -> dict | None:
    name = e.get("name") or ""
    if e.get("status") != "done" or not e.get("file") or e.get("kind") == "manual" or name.lower() == "письмо.txt":
        return None
    inv = e.get("invoice")                         # 0.56.0: определено при разборе; у прежних — по имени файла
    if inv is None:
        if not orders._INVOICE_NAME.search(name) or orders._KP_NAME.search(name):
            return None
        n, d, s = from_filename(name)
        inv = {"number": n, "date": d or iso_date(e.get("doc_date") or ""), "total": s}
    if not inv:
        return None
    sup = pricelists.supplier_name(e)
    if pricelists.is_own(e.get("supplier") or "", e.get("supplier_inn") or "", own):
        sup = pricelists.supplier_name({**e, "supplier": ""}) if e.get("mail") else ""      # прочитан покупатель — мы сами
    return {"file": e["file"], "supplier": sup, "number": inv.get("number") or "",
            "inv_date": inv.get("date") or iso_date(e.get("doc_date") or ""), "amount": inv.get("total"),
            "positions": ", ".join(str(m["pos"]) for m in e.get("matches") or []), "at": e.get("uploaded_at") or 0}


def merge_site(client_id: str, docs: list[dict]) -> None:
    init()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        rows = _all(con, client_id)
        by_file = {(r["folder"], r["file"]) for r in rows if r["file"]}
        for d in docs:
            if (d["folder"], d["file"]) in by_file:
                continue
            if any(_copy(r, d) for r in rows):
                continue
            hits = [r for r in rows if r["planfix_task"] and r["status"] != "cancelled"
                    and _same(r, d["internal"], d["number"], d["supplier"], d["amount"], d["inv_date"])]
            hits = hits or [r for r in rows if num_key(d["number"]) and num_key(r["number"])
                            and _same(r, d["internal"], d["number"], d["supplier"], d["amount"])]
            empty = [r for r in hits if not r["file"]]
            if len(empty) == 1:
                r = empty[0]
                f = {"file": d["file"], "folder": d["folder"], "positions": r["positions"] or d["positions"],
                     "inv_date": r["inv_date"] or d["inv_date"], "amount": r["amount"] or d["amount"]}
                _update(con, r["id"], **f)
                r.update(f)
            elif hits:
                continue                           # тот же счёт прислали ещё раз — вторая строка не нужна
            else:
                f = {**d, "client_id": client_id, "status": "new", "source": "site"}
                f["id"] = _insert(con, **f)
                rows.append({"planfix_task": None, "paid": None, **f})
            by_file.add((d["folder"], d["file"]))


# ---------- чтение ----------

def pay_state(r: dict) -> str:
    """full / part / none / unknown (этап уже после оплаты, а в ПланФиксе оплата не отмечена) / '' (не оплачиваем)."""
    if r["status"] in OUT:
        return ""
    a, p = r["amount"] or 0, r["paid"] or 0
    if p > 0:
        return "part" if a and p < a - 1 else "full"
    if r["planfix_task"] and r["status"] in ("way", "stock", "issue", "closed") and not r["stage"].startswith("04"):
        return "unknown"
    return "none"


def view(r: dict) -> dict:
    v = {k: r[k] for k in ("id", "internal", "folder", "supplier", "number", "inv_date", "positions", "amount", "paid",
                           "status", "file", "source", "title", "planfix_task", "stage", "note", "at", "updated_by")}
    v["pay"] = pay_state(r)
    v["left"] = round(max(0, (r["amount"] or 0) - (r["paid"] or 0)), 2) if (
        v["pay"] in ("part", "none") and r["status"] != "new") else 0   # новый счёт — ещё не наш долг
    v["warn"] = []
    if r["written_sum"] and r["amount"] and abs(r["written_sum"] - r["amount"]) >= 1:
        v["warn"].append(f"в номере счёта сумма {orders._fmt(r['written_sum'])} ₽, а стоимость заказа {orders._fmt(r['amount'])} ₽")
    if r["amount"] and r["paid"] and r["paid"] > r["amount"] + 1:
        v["warn"].append("оплачено больше стоимости")
    return v


def summary(rows: list[dict]) -> list[dict]:
    """Готовность по конкурсам. Позиции без счёта здесь не видны — это не «всё заказано»."""
    out: dict[str, dict] = {}
    for r in rows:
        if r["status"] in OUT:
            continue
        s = out.setdefault(r["internal"], {"internal": r["internal"], "total": 0, "paid": 0, "unmarked": 0, "stock": 0,
                                           "new": 0, "issue": 0, "amount": 0.0, "left": 0.0, "at": 0})
        s["at"] = max(s["at"], r["at"] or 0)
        if r["status"] == "new":                   # счёт пришёл, а заказа по нему нет: может, и не понадобится
            s["new"] += 1
            continue
        s["total"] += 1
        s["paid"] += r["pay"] == "full"
        s["unmarked"] += r["pay"] == "unknown"
        s["stock"] += r["status"] in DONE
        s["issue"] += r["status"] == "issue"
        s["amount"] = round(s["amount"] + (r["amount"] or 0), 2)
        s["left"] = round(s["left"] + r["left"], 2)
    for s in out.values():
        s["ready"] = s["total"] > 0 and s["stock"] == s["total"]
    return sorted(out.values(), key=lambda s: (-(int(re.sub(r"\D", "", s["internal"]) or 0) if norm_number(s["internal"]) else 0),
                                               s["internal"]))


def listing(client_id: str, internal: str = "") -> dict:
    init()
    with db.connect() as con:
        rows = [view(r) for r in _all(con, client_id) if not internal or r["internal"] == internal]
        st = con.execute("SELECT * FROM invoices_state WHERE client_id=?", (client_id,)).fetchone()
    rows.sort(key=lambda r: (-(r["at"] or 0), -r["id"]))
    return {"rows": rows, "summary": summary(rows), "statuses": STATUSES, "synced_at": st["synced_at"] if st else None,
            "error": st["error"] if st else ""}


# ---------- правки закупщика ----------

MANUAL_STATUSES = [s for s in STATUSES if s != "draft"]


def save(client_id: str, data: dict, by: str, folders: dict[str, str]) -> int:
    """Добавить покупку вручную или исправить строку. У строк с задачей данные ПланФикса не меняются — только позиции,
    примечание и «закрыт»."""
    init()
    f: dict = {}
    if "note" in data:
        f["note"] = str(data["note"] or "").strip()[:1000]
    if "positions" in data:
        f["positions"] = " ".join(str(data["positions"] or "").split())[:300]
    status = data.get("status")
    if status is not None and status not in STATUSES:
        raise InvoiceError("нет такого статуса")
    own = {}
    if "internal" in data:
        t = " ".join(str(data["internal"] or "").split())[:80]
        own["internal"] = norm_number(t) or t
        if not own["internal"]:
            raise InvoiceError("укажите конкурс")
    if "supplier" in data:
        own["supplier"] = " ".join(str(data["supplier"] or "").split())[:200]
        if not own["supplier"]:
            raise InvoiceError("укажите поставщика")
    if "number" in data:
        own["number"] = " ".join(str(data["number"] or "").split())[:60]
    if "inv_date" in data:
        t = str(data["inv_date"] or "").strip()
        own["inv_date"] = t if re.fullmatch(r"\d{4}-\d\d-\d\d", t) else iso_date(t)
        if t and not own["inv_date"]:
            raise InvoiceError("дата счёта — в виде 28.12.2026")
    for k, label in (("amount", "сумма"), ("paid", "оплачено")):
        if k in data:
            own[k] = money(data[k]) if data[k] not in (None, "", 0, "0") else None
            if data[k] not in (None, "", 0, "0") and own[k] is None:
                raise InvoiceError(f"{label} — положительное число")
    now = time.time()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        rid = data.get("id")
        if not rid:
            if not own.get("internal") or not own.get("supplier"):
                raise InvoiceError("укажите конкурс и поставщика")
            return _insert(con, client_id=client_id, folder=folders.get(own["internal"], ""), source="manual", at=now,
                           status=status or "topay", updated_by=by, **own, **f)
        row = con.execute("SELECT * FROM invoices WHERE id=? AND client_id=?", (int(rid), client_id)).fetchone()
        if not row:
            raise InvoiceError("счёт не найден — обновите страницу")
        if row["planfix_task"]:
            if status is not None and status != row["status"]:
                if {status, row["status"]} != {"stock", "closed"}:
                    raise InvoiceError("статус этого счёта ведётся в задаче ПланФикса — измените этап там")
                f["status"] = status
        else:
            f.update(own)
            if status is not None:
                f["status"] = status
            if row["file"]:
                f.pop("internal", None)            # файл лежит в папке своего конкурса
            elif "internal" in f:
                f["folder"] = folders.get(f["internal"], "")
        if f:
            _update(con, row["id"], **f, updated_by=by, updated_at=now)
        return row["id"]


def delete(client_id: str, row_id: int) -> None:
    """Удалить можно только внесённое вручную: счета из писем и задач появились бы снова — для них «не оплачиваем»."""
    init()
    with db.connect() as con:
        n = con.execute("DELETE FROM invoices WHERE id=? AND client_id=? AND source='manual' AND planfix_task IS NULL AND "
                        "file=''", (int(row_id), client_id)).rowcount
    if not n:
        raise InvoiceError("удалить можно только строку, внесённую вручную")


# ---------- Excel ----------

PAY = {"full": "оплачен", "part": "частично", "none": "не оплачен", "unknown": "не отмечена", "": ""}


def xlsx(rows: list[dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Счета"
    ws.append(["Конкурс", "Поставщик", "Счёт №", "Дата", "Позиции", "Сумма, ₽", "Оплачено, ₽", "Осталось, ₽", "Оплата",
               "Статус", "Этап ПланФикса", "Задача", "Файл", "Примечание"])
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append([None] * 14)
        n = ws.max_row
        d = date.fromisoformat(r["inv_date"]) if r["inv_date"] else None
        vals = [r["internal"], r["supplier"], r["number"], d, r["positions"], r["amount"], r["paid"], r["left"] or None,
                PAY[r["pay"]], STATUSES.get(r["status"], r["status"]), r["stage"], r["planfix_task"],
                r["file"].split("/")[-1], r["note"]]
        for i, v in enumerate(vals, 1):
            c = ws.cell(n, i, v)
            if isinstance(v, str):
                c.data_type = "s"                  # «=…» из письма поставщика — текст, а не формула
            elif i == 4 and v:
                c.number_format = "DD.MM.YYYY"
            elif i in (6, 7, 8) and v is not None:
                c.number_format = "#,##0.00"
    for col, w in zip("ABCDEFGHIJKLMN", (10, 30, 20, 12, 16, 14, 14, 14, 13, 14, 26, 10, 36, 36)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

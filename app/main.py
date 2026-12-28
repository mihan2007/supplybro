"""
SupplyBro — локальный сайт.

Страница «/» — выбор клиента → юр. лица → конкурса; по конкурсу показываются
документы конкурса (папка в Dropbox), анализ документов, карточка из «Реестра конкурсов» NocoDB и его спецификация.

Данные страница берёт из JSON-адресов /api/... (ниже). Сам сайт NocoDB только читает; записывает в NocoDB
обработчик (app/worker.py) после анализа. Документы и анализ — задачи в очереди обработчика.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import os
import re
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import access, chat, contract_map, db, invoices, mail, mail_inbox, mail_templates, offers, orders, planfix, price_summary, pricelists, supplier_brands, supplier_requests, supplier_threads, tender_list, tender_rename, supplier_base, spec_delete
from .noco_tables import own_table_async
from .config import Client, load_clients
from .analysis.corpus import TEXT_STATUSES
from .analysis import changes
from .analysis.run import ANALYSIS_MODELS, CLAUDE_MODEL, MSK, load_result
from .docs.names import fix_path
from .docs.pipeline import ARCHIVE_EXT, walk_docs
from .nocodb import NocoClient, NocoError
from .tenders import (DOC_SUBFOLDERS, FolderError, client_root, create_folder, folder_path, inside,
                      list_folders, next_number, norm_number, safe_name)

ROOT = Path(__file__).resolve().parent
VERSION_FILE = ROOT.parent / "VERSION"
APP_VERSION = VERSION_FILE.read_text(encoding="utf-8").strip() if VERSION_FILE.exists() else "dev"
# Коммит git, из которого собрана версия (0.25.0): файл пишет «Сервер - отправить версию»; на ноутбуке его нет.
COMMIT_FILE = ROOT / "COMMIT"
APP_COMMIT = COMMIT_FILE.read_text(encoding="utf-8").strip() if COMMIT_FILE.exists() else ""
DATA_DIR = Path(os.environ.get("DATA_DIR_IN_CONTAINER", "/data"))

# Поля «Реестра конкурсов», которые нужны для списка конкурсов и шапки карточки.
F_INTERNAL = "Внутренний номер"
F_NUMBER = "Номер конкурса"
F_TITLE = "Наименование предмета закупки"
F_STAGE = "Стадия"
F_DEADLINE = "Срок подачи заявок"
F_PRICE = "Начальная цена"
F_CURRENCY = "Валюта"
F_PROCEDURE = "Ссылка на процедуру"
F_SPEC_LINK = "Ссылка на спецификацию"
F_DOCS = "Перечень документов заявки"   # первая строка может быть «Участник: … (ИНН …)»
F_CUSTOMER = "Заказчик"
F_RESULT = "Статус конкурса (выиграли - проиграли)"   # есть только в «Реестре конкурсов» клиента «Наша»
NOT_SPECIFIED = "Не указано в документах"

# id таблицы NocoDB в ссылке вида https://app.nocodb.com/<ws>/<base>/<таблица>/<вид>
TABLE_ID_RE = re.compile(r"/(m[a-z0-9]{8,})(?:/|$|\?)")

# Описание адресов (/docs, /redoc, /openapi.json) выключено (0.16.0): сайт открыт в интернет, список адресов никому не нужен.
app = FastAPI(title="SupplyBro", version=APP_VERSION, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")

# Вход на сайт (0.7.0, app/access.py): при LOGIN_REQUIRED=1 без входа сайт не открывается, сотрудник видит только своих
# клиентов и делает только то, что разрешает его роль. Тогда админ-панель, страница сотрудника и страница входа включены
# всегда; при LOGIN_REQUIRED=0 — по своим настройкам, как раньше:
# - админ-панель учётных записей (/admin) — ADMIN_PANEL (app/admin.py, app/auth.py);
# - страница сотрудника (/user) — та же страница, что «/» (страница администратора), но без выбора модели анализа,
#   модели чата и поисковика цен — USER_PAGE (решение пользователя 29.10.2026);
# - страница входа (/login) — LOGIN_PAGE (app/login.py).
ADMIN_PANEL, USER_PAGE, LOGIN_PAGE = access.ADMIN_PANEL, access.USER_PAGE, access.LOGIN_PAGE
if ADMIN_PANEL:
    from . import admin
    app.include_router(admin.router)
if LOGIN_PAGE:
    from . import login
    app.include_router(login.router)
if access.LOGIN_REQUIRED:
    from . import auth
    auth.init()
    app.add_middleware(access.LoginMiddleware)
# Вход для агента Тима (0.48.0, app/bot_api.py): /api/bot/... — только чтение, по ключу из secrets/ (BOT_API_KEY_FILE).
from . import bot_api
app.include_router(bot_api.router)
# Заголовки безопасности — у всех ответов, и у отказов проходной (добавлена последней — значит, снаружи), 0.16.0.
app.add_middleware(access.SecurityHeaders)


db.init()


@app.exception_handler(NocoError)
async def noco_error_handler(_, exc: NocoError):
    # Ошибку NocoDB показываем на странице понятным текстом.
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(FolderError)
async def folder_error_handler(_, exc: FolderError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


# ---------- вспомогательное ----------

ALIVE_SECONDS = 60          # очередь обработчика молчит дольше — считаем, что обработчик не запущен
QUIET_WARN_SECONDS = 180    # задача столько не меняет шаг — показываем предупреждение (но она может быть жива)


OTHER_CLIENT = "конкурс другого клиента"
# Что видно о задаче чужого клиента (очередь обработчика общая): что очередь занята и сколько, без папки, шага и логина.
FOREIGN_KEEP = ("id", "kind", "status", "progress", "control", "created_at", "started_at", "updated_at", "finished_at")


def _foreign(job: dict) -> bool:
    """Задача клиента, к которому у вошедшего нет доступа (0.16.0). Вход выключен / администратор сайта — своё всё."""
    return not access.can_client(access.current_user(), str(job.get("client_id") or ""))


def job_view(job: dict | None, lanes: dict | None = None, active: list[dict] | None = None) -> dict | None:
    """Задача для страницы: сколько ждёт / идёт, когда было последнее действие, в какой очереди и кого ждёт,
    жив ли обработчик, кто запустил (started_by, 0.16.0). Задача чужого клиента — без папки, шага и логина."""
    if not job:
        return None
    if _foreign(dict(job)):
        job = {**{k: dict(job).get(k) for k in FOREIGN_KEEP}, "client_id": "", "folder": OTHER_CLIENT, "step": "",
               "message": "", "started_by": "", "other_client": True}
    now = time.time()
    j = {k: v for k, v in dict(job).items() if k != "params"}
    lanes = db.lanes_state() if lanes is None else lanes
    lane = db.LANES.get(j["kind"], "docs")
    beat = lanes.get(lane) or {}
    j.update(kind_title=db.KIND_TITLES.get(j["kind"], j["kind"]), lane=lane, lane_title=db.LANE_TITLES.get(lane, lane),
             age=round(now - (j.get("created_at") or now)),
             worker_alive=(now - beat["at"] < ALIVE_SECONDS) if beat.get("at") else None,   # None — неизвестно
             worker_seen=round(now - beat["at"]) if beat.get("at") else None)
    if j["status"] == "running":
        last = j.get("updated_at") or j.get("started_at") or now
        j.update(elapsed=round(now - (j.get("started_at") or now)), quiet=round(now - last),
                 quiet_warn=now - last > QUIET_WARN_SECONDS)
    elif j["status"] == "queued":
        active = db.active_jobs() if active is None else active
        same = [a for a in active if db.LANES.get(a["kind"], "docs") == lane]
        running = next((a for a in same if a["status"] == "running"), None)
        ahead = [a for a in same if a["status"] == "queued" and a["id"] < j["id"]]
        j["ahead"] = len(ahead)
        if running and running["id"] != j["id"]:
            other = _foreign(running)
            j["waiting_for"] = {"folder": OTHER_CLIENT if other else running["folder"],
                                "kind_title": db.KIND_TITLES.get(running["kind"], running["kind"]),
                                "step": "" if other else (running.get("step") or ""),
                                "elapsed": round(now - (running.get("started_at") or now))}
    return j


def get_client(client_id: str) -> Client:
    try:
        clients = load_clients()
    except Exception as exc:
        raise HTTPException(500, f"не удалось прочитать config/clients.json: {exc}")
    client = clients.get(client_id)
    if not client:
        raise HTTPException(404, f"клиент не найден: {client_id}")
    return client


def clean(value) -> str:
    """Текст поля без «Не указано в документах» и пустых значений."""
    text = str(value or "").strip()
    return "" if text in ("", NOT_SPECIFIED, "—", "None") else text


def first_line(value) -> str:
    text = clean(value)
    return next((ln.strip() for ln in text.splitlines() if ln.strip()), "")


def participants_of(record: dict, client: Client) -> list[str]:
    """Какие юр. лица клиента указаны участниками конкурса.

    Источники: колонка участника (если она есть в реестре) и строка «Участник: …»
    в «Перечне документов заявки» (её пишет агент, Шаг 7.1d).
    """
    texts = [str(record.get(client.nocodb.participant_column) or "")]
    docs = str(record.get(F_DOCS) or "")
    texts += [ln for ln in docs.splitlines()[:5] if ln.strip().lower().startswith("участник:")]
    found = []
    for entity in client.legal_entities:
        if any(entity.matches(t) for t in texts):
            found.append(entity.id)
    return found


def spec_table_id(link: str | None) -> str | None:
    m = TABLE_ID_RE.search(str(link or ""))
    return m.group(1) if m else None


# ---------- страницы ----------

def _page_html() -> str:
    """index.html со ссылками на app.js / app.css с номером версии (0.13.0): после обновления сайта браузер берёт
    новые файлы сам, в том числе во вкладках, открытых из панели «Конкурсы», — без Ctrl+F5."""
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    for name in ("app.js", "app.css"):
        html = html.replace(f'"/static/{name}"', f'"/static/{name}?v={APP_VERSION}"')
    return html


@app.get("/start")
def start_page():
    """Страница-приветствие (0.17.0): что умеет сайт и кнопка «Войти». Открыта без входа, данных не показывает."""
    return FileResponse(ROOT / "static" / "start.html", headers={"Cache-Control": "no-cache"})


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    """Поисковикам — не индексировать сайт (ТЗ стартовой страницы: внутренний сервис; продвигать — убрать)."""
    return "User-agent: *\nDisallow: /\n"


@app.get("/")
def index():
    return HTMLResponse(_page_html(), headers={"Cache-Control": "no-cache"})


if USER_PAGE:
    @app.get("/user")
    def user_page():
        """Страница сотрудника: та же index.html с пометкой в <body> (app.js прячет выбор моделей и их не отправляет)."""
        html = _page_html()
        html = html.replace("<body>", '<body class="user-mode" data-mode="user">', 1)
        html = html.replace("<title>SupplyBro — конкурсы</title>", "<title>SupplyBro — конкурсы (сотрудник)</title>", 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/invoices")
def invoices_page():
    """База счетов по всем конкурсам (0.56.0). Данные — /api/clients/…/invoices, там же проверка прав."""
    return FileResponse(ROOT / "static" / "invoices.html", headers={"Cache-Control": "no-cache"})


@app.get("/health")
def health() -> dict:
    """Проверка работоспособности: сайт жив, папка данных доступна для записи."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        probe = DATA_DIR / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        data_ok = True
    except Exception:
        data_ok = False
    info = {"status": "ok" if data_ok else "degraded", "version": APP_VERSION}
    if APP_COMMIT:
        info["commit"] = APP_COMMIT
    return info


# ---------- данные для страницы ----------

@app.get("/api/clients")
def api_clients():
    """Клиенты и их юр. лица — для первых двух выпадающих списков."""
    try:
        clients = load_clients()
    except Exception as exc:
        raise HTTPException(500, f"не удалось прочитать config/clients.json: {exc}")
    user = access.current_user()
    return {
        "version": APP_VERSION,
        "clients": [
            {"id": c.id, "name": c.name,
             "entities": [{"id": e.id, "name": e.name, "inn": e.inn} for e in c.legal_entities]}
            for c in clients.values() if access.can_client(user, c.id)
        ],
    }


@app.get("/api/clients/{client_id}/tenders")
async def api_tenders(client_id: str, entity: str | None = None, fresh: bool = False):
    """Конкурсы клиента: записи «Реестра конкурсов» NocoDB + папки конкурсов в Dropbox.

    У записи NocoDB указывается её папка (по внутреннему номеру в начале имени папки).
    Папки, для которых записи в NocoDB ещё нет, идут отдельными строками (id «f:<папка>»).
    """
    client = get_client(client_id)
    noco = NocoClient(client.nocodb)
    reg_id = client.nocodb.registry_table_id
    has_participant_col, rows, noco_error = False, [], ""
    try:
        meta = await noco.table_meta(reg_id, fresh)
        titles = {c["title"] for c in meta["columns"]}
        has_participant_col = client.nocodb.participant_column in titles
        wanted = [F_INTERNAL, F_NUMBER, F_TITLE, F_STAGE, F_DEADLINE, F_SPEC_LINK, F_DOCS,
                  F_CUSTOMER, F_PRICE, F_CURRENCY, F_RESULT]          # заказчик, НМЦ, итог — для панели (0.13.0)
        if has_participant_col:
            wanted.append(client.nocodb.participant_column)
        fields = ["Id"] + [f for f in wanted if f in titles]
        # Список хранится 2 мин (кнопка «Обновить из NocoDB» и окончание анализа — fresh): вкладки, открытые из
        # панели «Конкурсы», не читают реестр заново (0.13.0).
        rows = await noco.records(reg_id, fields=fields, sort="-Id", cache=True, fresh=fresh)
    except NocoError as exc:
        noco_error = str(exc)  # папки всё равно показываем

    folders = list_folders(client)
    by_number = _folders_by_number(folders)
    try:
        client_root(client)
        folders_error = ""
    except FolderError as exc:
        folders_error = str(exc)

    tenders, used_folders, numbers = [], set(), set()
    for r in rows:
        item = _noco_item(r, client, by_number)
        if not item:
            continue  # пустые строки реестра
        norm = norm_number(item["internal"])
        if norm:
            numbers.add(norm)
        if item["folder"]:
            used_folders.add(item["folder"])
        if entity and item["participants"] and entity not in item["participants"]:
            continue  # конкурс другого юр. лица
        tenders.append(item)
    for f in folders:
        if f["number"]:
            numbers.add(f["number"])
        if f["name"] in used_folders:
            continue
        tenders.append(_folder_item(f))
    return {"participant_column": client.nocodb.participant_column,
            "participant_column_exists": has_participant_col,
            "noco_error": noco_error,
            "folders_error": folders_error,
            "next_number": next_number(numbers),
            "tenders": tenders}


def _folders_by_number(folders: list[dict]) -> dict[str, str]:
    """Внутренний номер → имя папки (первая, если папок с одним номером несколько)."""
    by_number: dict[str, str] = {}
    for f in folders:
        if f["number"] and f["number"] not in by_number:
            by_number[f["number"]] = f["name"]
    return by_number


def _noco_item(r: dict, client: Client, by_number: dict[str, str]) -> dict | None:
    """Строка списка конкурсов из записи «Реестра конкурсов» (None — пустая строка реестра)."""
    internal, number = clean(r.get(F_INTERNAL)), clean(r.get(F_NUMBER))
    if not internal and not number:
        return None
    norm = norm_number(internal)
    return {
        "id": str(r["Id"]),
        "source": "nocodb",
        "internal": internal,
        "number": number,
        "title": first_line(r.get(F_TITLE)),
        "stage": first_line(r.get(F_STAGE)),
        "deadline": first_line(r.get(F_DEADLINE)),
        "participants": participants_of(r, client),
        "has_spec": bool(spec_table_id(r.get(F_SPEC_LINK))),
        "folder": by_number.get(norm) if norm else None,
        **tender_list.brief(r.get(F_CUSTOMER), r.get(F_TITLE), r.get(F_STAGE), r.get(F_DEADLINE),
                            r.get(F_PRICE), r.get(F_CURRENCY), r.get(F_RESULT)),
    }


def _folder_item(f: dict) -> dict:
    """Строка списка конкурсов для папки в Dropbox без записи в NocoDB (id «f:<папка>»)."""
    title = f["name"][len(f["number"] or ""):].strip() if f["number"] else f["name"]
    return {
        "id": "f:" + f["name"], "source": "folder", "internal": f["number"] or "", "number": "",
        "title": title, "stage": "", "deadline": "", "participants": [], "has_spec": False,
        "folder": f["name"], **tender_list.brief(None, title, None, None, None, None, None),
    }


@app.get("/api/clients/{client_id}/tender-brief")
async def api_tender_brief(client_id: str, id: str):
    """Один конкурс в том же виде, что строка списка (0.13.0): вкладка, открытая из панели «Конкурсы», показывает
    конкурс сразу — одна запись NocoDB вместо всего реестра; полный список (для выпадающего) догружается следом."""
    client = get_client(client_id)
    folders = list_folders(client)
    if id.startswith("f:"):
        f = next((x for x in folders if x["name"] == id[2:]), None)
        if not f:
            raise HTTPException(404, "папка конкурса не найдена")
        return {"tender": _folder_item(f)}
    if not id.isdigit():
        raise HTTPException(400, "неверный номер записи")
    try:
        record = await NocoClient(client.nocodb).record(client.nocodb.registry_table_id, int(id))
    except NocoError as exc:
        raise HTTPException(502, str(exc))
    item = _noco_item(record, client, _folders_by_number(folders))
    if not item:
        raise HTTPException(404, "запись реестра пустая")
    return {"tender": item}


@app.get("/api/clients/{client_id}/tenders/{record_id}")
async def api_tender(client_id: str, record_id: int, view: str | None = None, fresh: bool = False):
    """Карточка конкурса: поля выбранного представления «Реестра конкурсов»."""
    client = get_client(client_id)
    noco = NocoClient(client.nocodb)
    reg_id = client.nocodb.registry_table_id
    meta = await noco.table_meta(reg_id, fresh)
    chosen = noco.pick_view(meta, view, client.nocodb.default_registry_view)
    record = await noco.record(reg_id, record_id)

    if chosen:
        columns = await noco.view_columns(reg_id, chosen["id"], fresh)
    else:
        columns = [{"title": c["title"], "uidt": c["uidt"]} for c in meta["columns"]]
    fields = [{"title": c["title"], "uidt": c["uidt"], "value": record.get(c["title"])} for c in columns]
    card_on = access.block_on("card")                # раздел выключен сотруднику — только шапка конкурса (0.11.0)
    spec_on = access.block_on("spec")

    # Ссылка на спецификацию — только на таблицу своей базы (0.16.1: в копии базы ссылки ведут в старую базу —
    # тогда ссылка на таблицу с тем же названием в своей базе).
    spec_id = spec_table_id(record.get(F_SPEC_LINK))
    own_spec = await own_table_async(client.nocodb, spec_id) if spec_id and spec_on else None
    spec_link = (clean(record.get(F_SPEC_LINK)) if own_spec == spec_id else noco.table_link(own_spec)) if own_spec else ""
    return {
        "id": record_id,
        "internal": clean(record.get(F_INTERNAL)),
        "number": clean(record.get(F_NUMBER)),
        "title": first_line(record.get(F_TITLE)),
        "stage": first_line(record.get(F_STAGE)),
        "deadline": first_line(record.get(F_DEADLINE)),
        "price": clean(record.get(F_PRICE)),
        "currency": clean(record.get(F_CURRENCY)),
        "participants": participants_of(record, client),
        "links": {
            "procedure": clean(record.get(F_PROCEDURE)),
            "nocodb": noco.table_link(reg_id, (meta["views"][0]["id"] if meta["views"] else None), record_id) if card_on else "",
            "spec": spec_link,
        },
        "views": meta["views"] if card_on else [],
        "view": chosen if card_on else None,
        "fields": fields if card_on else [],
        "card_off": not card_on,
    }


@app.post("/api/clients/{client_id}/tenders/{record_id}/delete")
async def api_tender_delete(client_id: str, record_id: int, data: dict = Body(...)):
    """Удалить конкурс из NocoDB (0.37.0) — спецификацию и запись реестра вместе; только администратор сайта.
    data: {confirm: внутренний номер конкурса — как его ввёл администратор}. Перед удалением — копия (spec_delete)."""
    if not access.is_admin():
        raise HTTPException(403, "удалять конкурсы из NocoDB может только администратор сайта")
    client = get_client(client_id)
    noco = NocoClient(client.nocodb)
    record = await noco.record(client.nocodb.registry_table_id, record_id, fresh=True)
    internal, number = clean(record.get(F_INTERNAL)), clean(record.get(F_NUMBER))
    want = norm_number(internal) or internal
    got = str(data.get("confirm") or "").strip()
    if not got or (norm_number(got) or got) != want:
        raise HTTPException(400, f"для подтверждения впишите номер конкурса: {internal or record_id}")
    table_id = await _spec_table(client, noco, record, True)
    rows, columns = [], []
    if table_id:
        meta = await noco.table_meta(table_id, True)
        rows = await noco.records(table_id, fresh=True)
        columns = [c["title"] for c in meta["columns"]]
    folder = _folders_by_number(list_folders(client)).get(norm_number(internal) or "")
    fpath = None
    if folder:
        try:
            fpath = folder_path(client, folder)
        except FolderError:
            fpath = None
    me = access.current_user() or {}
    try:
        res = await asyncio.to_thread(spec_delete.delete, client, record=record, table_id=table_id, internal=internal,
                                       number=number, folder_path=fpath, rows=rows, columns=columns,
                                       actor=me.get("login", ""))
    except spec_delete.SpecDeleteError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    res["folder"] = folder or ""
    if folder and data.get("with_folder"):
        try:
            res["trash"] = await asyncio.to_thread(spec_delete.trash_folder, client, folder)
            res["done"].append(f"папка «{folder}» → «{res['trash']}»")
            res["folder"] = ""
        except spec_delete.SpecDeleteError as exc:
            res["warnings"].append(f"папка не перемещена: {exc}")
    return res


@app.post("/api/clients/{client_id}/folders/delete")
def api_folder_delete(client_id: str, data: dict = Body(...)):
    """Конкурс без записи в NocoDB (только папка): папка → «#Удалённые конкурсы» (0.37.0) — только администратор
    сайта. data: {folder, confirm: номер конкурса или имя папки}."""
    if not access.is_admin():
        raise HTTPException(403, "удалять конкурсы может только администратор сайта")
    client = get_client(client_id)
    folder = str(data.get("folder") or "")
    want = norm_number(folder) or folder
    got = str(data.get("confirm") or "").strip()
    if not got or (norm_number(got) or got) != want:
        raise HTTPException(400, f"для подтверждения впишите: {want}")
    try:
        trash = spec_delete.trash_folder(client, folder)
    except spec_delete.SpecDeleteError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {"done": [f"папка «{folder}» → «{trash}»"], "warnings": [], "trash": trash, "folder": ""}


@app.get("/api/clients/{client_id}/tenders/{record_id}/spec")
async def api_spec(client_id: str, record_id: int, view: str | None = None, fresh: bool = False,
                   suppliers_fresh: bool = False):
    """Спецификация конкурса: строки выбранного представления его таблицы + наши поставщики по брендам (0.26.0)."""
    client = get_client(client_id)
    noco = NocoClient(client.nocodb)
    record = await noco.record(client.nocodb.registry_table_id, record_id)
    table_id = await _spec_table(client, noco, record, fresh)
    if not table_id:
        return {"found": False}

    meta = await noco.table_meta(table_id, fresh)
    chosen = noco.pick_view(meta, view, client.nocodb.default_spec_view)
    if chosen:
        columns = await noco.view_columns(table_id, chosen["id"], fresh)
    else:
        columns = [{"title": c["title"], "uidt": c["uidt"]} for c in meta["columns"]]
    rows = await noco.records(table_id, view_id=chosen["id"] if chosen else None)
    brands = await _spec_brands(client, noco, table_id, meta, columns, rows, fresh or suppliers_fresh)
    columns, rows = await _spec_extra(noco, table_id, meta, columns, rows)
    return {
        "brands": brands,
        "found": True,
        "table_id": table_id,
        "title": meta["title"],
        "link": noco.table_link(table_id, chosen["id"] if chosen else None),
        "views": meta["views"],
        "view": chosen,
        "columns": columns,
        "rows": [{c["title"]: r.get(c["title"]) for c in columns} for r in rows],
    }


async def _spec_table(client: Client, noco: NocoClient, record: dict, fresh: bool = False) -> str | None:
    """Таблица спецификации конкурса. Только таблица своей базы (0.16.1): ссылка в чужую базу — таблица с тем же
    названием в своей или запасной путь: таблица названа внутренним номером (К939) или «Спецификация — <номер>»."""
    table_id = await own_table_async(client.nocodb, spec_table_id(record.get(F_SPEC_LINK)))
    if not table_id:
        for title in (clean(record.get(F_INTERNAL)), f"Спецификация — {clean(record.get(F_NUMBER))}"):
            if title and (table_id := await noco.find_table_by_title(title, fresh)):
                break
    return table_id if table_id and not str(table_id).startswith("pending:") else None


# Колонки, которые спецификация на сайте показывает всегда, в любом представлении (спрятанные в нём — дочитываются):
# (колонка таблицы, название на сайте, после каких колонок поставить — первая найденная).
# 0.39.1 — «НМЦ за ед.» (пользователь 26.11.2026: «чтобы было наглядно… сразу после «Ед. изм.», перед лучшими ценами»);
# 0.40.0 — «в спецификацию нужно добавить бренд и страну производителя».
SPEC_ALWAYS = [
    ("Производитель", "Производитель", ("Марка/модель", "Наименование позиции")),
    ("Страна происхождения", "Страна происхождения", ("Производитель", "Марка/модель", "Наименование позиции")),
    ("Стоимость НМЦ", "НМЦ за ед.", ("Ед. изм.", "Кол-во", "Марка/модель", "Наименование позиции")),
]


async def _spec_extra(noco: NocoClient, table_id: str, meta: dict, columns: list[dict],
                      rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Колонки SPEC_ALWAYS — в ответе спецификации всегда (NocoDB не меняется). Нет колонки в таблице — пропуск."""
    have = {c["title"]: c for c in meta["columns"]}
    want = [(src, show, after) for src, show, after in SPEC_ALWAYS if src in have]
    if not want:
        return columns, rows
    shown = {c["title"] for c in columns}
    missing = [src for src, _, _ in want if src not in shown]
    extra: dict = {}
    if missing:
        if not rows or "Id" not in rows[0]:
            want = [w for w in want if w[0] in shown]
        else:
            try:
                full = await noco.records(table_id, fields=["Id", *missing])
                extra = {r.get("Id"): r for r in full}
            except (NocoError, RuntimeError):
                want = [w for w in want if w[0] in shown]
    cols = [c for c in columns if c["title"] not in {src for src, _, _ in want}]
    for src, show, after in want:
        titles = [c["title"] for c in cols]
        at = next((titles.index(t) + 1 for t in after if t in titles), len(cols))
        cols.insert(at, {"title": show, "uidt": have[src].get("uidt") or "SingleLineText"})
    out = []
    for r in rows:
        add = extra.get(r.get("Id")) or {}
        nr = {k: v for k, v in r.items() if k not in {src for src, _, _ in want}}
        for src, show, _ in want:
            nr[show] = r[src] if src in r else add.get(src)
        out.append(nr)
    return cols, out


async def _spec_brands(client: Client, noco: NocoClient, table_id: str, meta: dict, columns: list[dict],
                       rows: list[dict], fresh: bool) -> dict:
    """Наши поставщики по брендам позиций (0.26.0). Колонки марки / производителя, спрятанные в представлении
    («Сбор цен» у К939 без «Производителя»), дочитываются одним запросом. Ошибка — {error}, спецификация остаётся."""
    try:
        shown = {c["title"] for c in columns}
        brand_cols = [c["title"] for c in meta["columns"] if supplier_brands.BRAND_COL_RE.search(c["title"])
                      and "стран" not in c["title"].lower() and "," not in c["title"]]
        missing = [t for t in brand_cols if t not in shown]
        src = rows
        if missing and rows and "Id" in rows[0]:
            try:
                full = await noco.records(table_id, fields=["Id", *missing])
                by_id = {r.get("Id"): r for r in full}
                src = [{**r, **{k: v for k, v in by_id.get(r.get("Id"), {}).items() if k != "Id"}} for r in rows]
            except NocoError:
                pass
        return await supplier_brands.for_spec(client, src, fresh)
    except Exception as exc:                       # noqa: BLE001 — без поставщиков спецификация всё равно нужна
        return {"error": f"поставщики по брендам: {exc}"}


# ---------- почтовые ящики сотрудника (0.27.0) ----------

def _mail_call(fn, *args):
    try:
        return fn(*args)
    except (mail.MailError, supplier_requests.RequestError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/me/mailboxes")
def api_mailboxes():
    """Свои почтовые ящики (без паролей) и состояние чтения почты (0.28.0)."""
    owner = mail.owner_key()
    boxes = _mail_call(mail.list_boxes, owner)
    st = mail_inbox.states(owner)
    for b in boxes:
        s = st.get(b["id"]) or {}
        b["inbox"] = {"checked_at": s.get("checked_at"), "ok": s.get("ok"), "error": s.get("error", ""),
                      "new_count": s.get("new_count", 0), "poll_now": bool(s.get("poll_now"))}
    me = access.current_user() or {}
    shared = owner if owner and owner != me.get("login") else ""
    return {"boxes": boxes, "poll_minutes": mail_inbox.POLL_MINUTES, "shared_with": shared}


# ---------- ответы поставщиков: почта (0.28.0) ----------

@app.get("/api/me/inbox")
def api_inbox():
    """«Неразобранная почта» сотрудника и конкурсы, по которым он отправлял запросы (для выбора)."""
    owner = mail.owner_key()
    return {"letters": mail_inbox.unmatched(owner), "skipped": mail_inbox.skipped(owner),
            "tenders": mail_inbox.owner_tenders(owner), "skipped_days": mail_inbox.SKIPPED_DAYS}


@app.post("/api/me/inbox/poll")
def api_inbox_poll():
    """«Проверить почту сейчас»: обработчик проверит ящики в ближайшие 10 с."""
    return {"boxes": mail_inbox.request_poll(mail.owner_key())}


@app.post("/api/me/inbox/{inbox_id}/assign")
def api_inbox_assign(inbox_id: int, data: dict = Body(...)):
    """Отнести письмо к конкурсу (из тех, по которым сотрудник отправлял запросы): в папку конкурса и в разбор цен."""
    client_id, internal = str(data.get("client_id") or ""), str(data.get("internal") or "")
    if access.LOGIN_REQUIRED and not access.can_client(access.current_user(), client_id):
        raise HTTPException(403, "у вашей учётной записи нет доступа к этому клиенту")
    return {"result": _mail_call(mail_inbox.assign, mail.owner_key(), inbox_id, client_id, internal)}


@app.post("/api/me/inbox/{inbox_id}/ignore")
def api_inbox_ignore(inbox_id: int):
    _mail_call(mail_inbox.ignore, mail.owner_key(), inbox_id)
    return {"ok": True}


@app.get("/api/me/mailboxes/preset")
def api_mailbox_preset(address: str = ""):
    return mail.preset(address)


@app.post("/api/me/mailboxes")
def api_mailbox_save(data: dict = Body(...)):
    """Добавить ящик (без id) или изменить свой (пустой пароль — прежний); после сохранения — проверка входа."""
    owner = mail.owner_key()
    box = _mail_call(mail.save_box, owner, data)
    check = _mail_call(mail.check_box, owner, box["id"])
    return {"box": _mail_call(mail.get_box, owner, box["id"]), "check": check}


@app.post("/api/me/mailboxes/{box_id}/check")
def api_mailbox_check(box_id: int):
    owner = mail.owner_key()
    check = _mail_call(mail.check_box, owner, box_id)
    return {"box": _mail_call(mail.get_box, owner, box_id), "check": check}


@app.post("/api/me/mailboxes/{box_id}/default")
def api_mailbox_default(box_id: int):
    _mail_call(mail.set_default, mail.owner_key(), box_id)
    return {"ok": True}


@app.post("/api/me/mailboxes/{box_id}/delete")
def api_mailbox_delete(box_id: int):
    _mail_call(mail.delete_box, mail.owner_key(), box_id)
    return {"ok": True}


# ---------- запросы цен поставщикам по почте (0.27.0) ----------

async def _request_context(client: Client, record_id: int) -> dict:
    """Конкурс, строки спецификации (все колонки) и поставщики по брендам (все, без ограничения сводки)."""
    noco = NocoClient(client.nocodb)
    record = await noco.record(client.nocodb.registry_table_id, record_id)
    internal = clean(record.get(F_INTERNAL)) or f"№{record_id}"
    table_id = await _spec_table(client, noco, record)
    rows = await noco.records(table_id) if table_id else []
    try:
        brands = await supplier_brands.for_spec(client, rows, limit=None) if rows else {}
    except Exception as exc:                       # noqa: BLE001 — без поставщиков остаётся письмо «другому адресату»
        brands = {"error": str(exc)}
    return {"record": record, "internal": internal, "title": clean(record.get(F_TITLE)), "rows": rows,
            "brands": brands, "has_spec": bool(table_id)}


@app.get("/api/clients/{client_id}/tenders/{record_id}/requests")
async def api_requests(client_id: str, record_id: int, folder: str = ""):
    """Черновики писем поставщикам по позициям спецификации, свои ящики и журнал отправленных по конкурсу."""
    client = get_client(client_id)
    ctx = await _request_context(client, record_id)
    owner = mail.owner_key()
    boxes = mail.list_boxes(owner)
    box = next((b for b in boxes if b["is_default"]), boxes[0] if boxes else None)
    data = supplier_requests.drafts(client_id=client.id, base_id=client.nocodb.base_id, internal=ctx["internal"],
                                    title=ctx["title"], rows=ctx["rows"], brands=ctx["brands"], box=box,
                                    user=access.current_user())
    return {
        **data,
        "internal": ctx["internal"],
        "has_spec": ctx["has_spec"],
        "brands_error": (ctx["brands"] or {}).get("error", ""),
        "boxes": boxes,
        "journal": supplier_requests.journal(client.id, ctx["internal"]),
        "inbox": mail_inbox.for_tender(client.id, ctx["internal"]),
        "threads": supplier_threads.threads(client.id, ctx["internal"]),
        "me": mail.owner_key(),
        "can_send": access.can(access.current_user(), "purchase") if access.LOGIN_REQUIRED else True,
        "title": ctx["title"],
        "templates": mail_templates.listing(client.id),          # шаблоны писем (0.45.0)
    }


@app.get("/api/clients/{client_id}/requests/summary")
def api_requests_summary(client_id: str, internal: str = ""):
    """Коротко о письмах конкурса (0.35.0) — только из базы сайта, без NocoDB: для строки этапов и значка вкладки
    «Письма», пока сама вкладка не открыта (черновики писем строятся только при её открытии)."""
    client = get_client(client_id)
    internal = clean(internal)
    if not internal:
        return {"sent": 0, "answered": 0, "waiting": 0, "letters": 0, "threads": []}
    journal = [j for j in supplier_requests.journal(client.id, internal) if j["status"] == "sent" and j.get("kind") != "reply"]
    inbox = mail_inbox.for_tender(client.id, internal)
    threads = supplier_threads.threads(client.id, internal)
    answered = {x["request_id"] for x in inbox if x.get("request_id")}
    return {"sent": len({j["supplier_id"] or j["to_addr"] for j in journal}),
            "answered": len(threads) or len({j["id"] for j in journal if j["id"] in answered}),
            "waiting": sum(1 for t in threads if t.get("waiting")), "letters": len(inbox), "threads": threads}


@app.post("/api/clients/{client_id}/tenders/{record_id}/requests/send")
async def api_requests_send(client_id: str, record_id: int, folder: str = "", entity: str = "",
                            data: str = Form(...), files: list[UploadFile] | None = File(None)):
    """Отправить выбранные письма с ящика сотрудника. Форма (0.46.0): data — JSON {box_id, with_xlsx, letters:
    [{key, supplier_id, supplier_name, to, subject, body, positions, docs: [пути папки конкурса], uploads: [№ файла
    в files]}]}, files — файлы с компьютера. Позиции письма — только из спецификации конкурса."""
    try:
        data = json.loads(data)
    except (ValueError, TypeError):
        raise HTTPException(400, "данные писем не разобраны — обновите страницу") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "данные писем не разобраны — обновите страницу")
    client = get_client(client_id)
    ctx = await _request_context(client, record_id)
    positions = supplier_requests.positions_from_rows(ctx["rows"])
    try:
        box_id = int(data.get("box_id") or 0)
    except (TypeError, ValueError):
        box_id = 0
    if not box_id:
        raise HTTPException(400, "выберите почтовый ящик, с которого отправлять")
    owner = mail.owner_key()
    # Шаблоны (0.45.0; с 0.45.2 — у каждого письма свой): «приложить реквизиты» — карточка реквизитов юр. лица
    # (запрос счёта на оплату); галочки вложений — у письма (with_xlsx, with_requisites).
    extra = []
    letters = [L for L in (data.get("letters") or []) if isinstance(L, dict)]
    for L in letters:
        if L.get("template_id") and not mail_templates.get(client.id, L.get("template_id")):
            raise HTTPException(400, "шаблон письма не найден — обновите страницу")
    # Документы к письмам (0.46.0): ТЗ, чертежи из папки конкурса и файлы с компьютера — у каждого письма свои.
    rels = [str(x) for L in letters for x in (L.get("docs") or [])]
    by_path, ups = await _read_attachments(client, folder, rels, files)
    for L in letters:
        att = [by_path[str(r)] for r in dict.fromkeys(str(x) for x in (L.get("docs") or []))]
        for i in L.get("uploads") or []:
            if not isinstance(i, int) or not 0 <= i < len(ups):
                raise HTTPException(400, "вложение письма не найдено — обновите страницу")
            att.append(ups[i])
        try:
            supplier_threads.check_attachments(att)
        except supplier_threads.ThreadError as exc:
            raise HTTPException(400, f"{L.get('supplier_name') or 'другой адресат'}: {exc}") from None
        L["_docs"] = att
    if any(L.get("with_requisites") for L in letters):
        path, who = mail_templates.requisites_file(client, _entity(client, entity) or None)
        if not path or not path.is_file():
            raise HTTPException(400, f"карточки реквизитов{' ' + who if who else ''} нет в материалах юр. лица — "
                                     "снимите «📎 реквизиты» в письме или добавьте карточку")
        extra.append((path.name, path.read_bytes(),
                      "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                      if path.suffix.lower() == ".docx" else "application/octet-stream"))

    def run():
        return supplier_requests.send(owner=owner, user=access.current_user(), client_id=client.id,
                                      base_id=client.nocodb.base_id, record_id=record_id, internal=ctx["internal"],
                                      folder=folder, box_id=box_id, letters=letters,
                                      positions=positions, with_xlsx=bool(data.get("with_xlsx", True)),
                                      extra_attachments=extra)

    results = await asyncio.to_thread(_mail_call, run)
    return {"results": results, "journal": supplier_requests.journal(client.id, ctx["internal"])}


# ---------- переписка с поставщиками (0.32.0) ----------

async def _internal_of(client: Client, record_id: int) -> str:
    record = await NocoClient(client.nocodb).record(client.nocodb.registry_table_id, record_id)
    return clean(record.get(F_INTERNAL)) or f"№{record_id}"


# ---------- «Отчёты»: карта исполнения контракта (0.53.0) ----------

def _map_client(client_id: str) -> Client:
    client = get_client(client_id)
    if not access.block_on("card"):                 # в отчёте — сумма договора и сроки, как в карточке NocoDB
        raise HTTPException(403, "раздел «NocoDB — карточка конкурса» для вашей учётной записи выключен")
    return client


async def _map_noco(client: Client, internal: str, record: dict, fresh: bool) -> tuple[list[dict] | None, dict]:
    """Партии из спецификации и условия из реестра. Закупщики ведут их в старой базе «Наша» (как и для Тима,
    bot_api._spec_base) — только чтение; чего там нет — из записи базы сайта. Не прочиталось — отчёт без партий."""
    pick = lambda r: {"term": clean(r.get("Срок поставки")) or clean(r.get("Фактор: Требуемый срок поставки")),
                      "penalty": clean(r.get("Фактор: Пени за просрочку поставки 10 / 20 / 30 дней"))}
    own, rows = pick(record), None
    noco = NocoClient(replace(client.nocodb, base_id=bot_api._spec_base(client)))
    try:
        if access.block_on("spec"):
            table = await noco.find_table_by_title(internal, fresh)
            if table:
                titles = {c["title"] for c in (await noco.table_meta(table))["columns"]}
                rows = contract_map.spec_rows(await noco.records(
                    table, fields=[f for f in contract_map.SPEC_FIELDS if f in titles], cache=True, fresh=fresh))
        reg = await noco.find_table_by_title("Реестр конкурсов")
        found = (await noco._get(f"/tables/{reg}/records", {"where": f"(Внутренний номер,eq,{internal})", "limit": 2})
                 ).get("list") or [] if reg else []
        if len(found) == 1:
            old = pick(found[0])
            own = {k: old[k] or own[k] for k in own}
    except NocoError:
        pass
    return rows or None, own


@app.get("/api/clients/{client_id}/tenders/{record_id}/contract-map")
async def api_contract_map(client_id: str, record_id: int, fresh: bool = False):
    """Карта исполнения контракта: задачи проекта ПланФикса + сумма договора из NocoDB + условия пеней из базы сайта."""
    client = _map_client(client_id)
    if not planfix.enabled(client.id):
        return {"ok": False, "reason": "Для этого клиента ПланФикс не подключён: в нём ведутся только конкурсы «Нашей компании»."}
    record = await NocoClient(client.nocodb).record(client.nocodb.registry_table_id, record_id)
    internal = clean(record.get(F_INTERNAL))
    if not internal:
        return {"ok": False, "reason": "У конкурса нет внутреннего номера — проект в ПланФиксе не найти."}
    try:
        data = await planfix.load(internal, fresh)
    except planfix.PlanfixError as exc:
        return {"ok": False, "reason": f"Отчёт не построен: {exc}."}
    if not data:
        return {"ok": False, "reason": f"В ПланФиксе нет проекта {internal}. Он появляется, когда конкурс выигран."}
    saved = db.contract_terms(client.id, client.nocodb.base_id, internal)
    report = contract_map.build(data, saved["terms"], contract_map.parse_money(record.get("Сумма договора")),
                                datetime.now(MSK).date(), *await _map_noco(client, internal, record, fresh))
    return {"ok": True, "internal": internal, "loaded_at": data["loaded_at"], "terms": saved["terms"],
            "terms_by": saved["updated_by"], "terms_at": saved["updated_at"],
            "can_edit": access.can(access.current_user(), "analyze") if access.LOGIN_REQUIRED else True, **report}


@app.post("/api/clients/{client_id}/tenders/{record_id}/contract-map/terms")
async def api_contract_terms(client_id: str, record_id: int, data: dict = Body(...)):
    client = _map_client(client_id)
    internal = await _internal_of(client, record_id)
    try:
        terms = contract_map.clean_terms(data)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    db.save_contract_terms(client.id, client.nocodb.base_id, internal, terms)
    return {"terms": terms}


def _thread_call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except (mail.MailError, supplier_requests.RequestError, supplier_threads.ThreadError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/clients/{client_id}/tenders/{record_id}/requests/thread")
async def api_requests_thread(client_id: str, record_id: int, key: str, folder: str = ""):
    """Письма переписки с одним поставщиком по конкурсу (наши и его), по времени."""
    client = get_client(client_id)
    internal = await _internal_of(client, record_id)
    data = _thread_call(supplier_threads.messages, client, client.id, internal, key)
    data["boxes"] = mail.list_boxes(mail.owner_key())
    return data


async def _read_attachments(client: Client, folder: str, rels: list[str], uploads) -> tuple[dict, list]:
    """Вложения писем поставщикам (0.46.0): файлы папки конкурса (как «скачать файл»: внутри папки и с проверкой
    раздела) и с компьютера. Возвращает ({путь: (имя, байты, mime)}, [(имя, байты, mime)] по порядку uploads)."""
    limit = supplier_threads.ATTACH_MAX_MB * 1024 * 1024 * 3       # всего на запрос; на одно письмо — ATTACH_MAX_MB
    total = 0
    by_path: dict = {}
    if rels:
        base = folder_path(client, folder)
        for rel in dict.fromkeys(rels):
            blk = _file_block(rel)
            if blk and not access.block_on(blk):
                raise HTTPException(403, f"«{fix_path(rel)}» — из раздела, выключенного для вашей учётной записи")
            target = inside(base, rel)
            if not target.is_file():
                raise HTTPException(400, f"файла «{fix_path(rel)}» нет в папке конкурса — обновите страницу")
            total += target.stat().st_size
            if total > limit:
                raise HTTPException(400, "вложений слишком много — почта такие письма не примет; отправьте частями")
            name = fix_path(rel).split("/")[-1]
            by_path[rel] = (name, target.read_bytes(), mimetypes.guess_type(name)[0] or "application/octet-stream")
    ups = []
    for up in uploads or []:
        name = Path((up.filename or "").replace("\\", "/")).name or "файл"
        data = await up.read(limit - total + 1)
        total += len(data)
        if total > limit:
            raise HTTPException(400, "вложений слишком много — почта такие письма не примет; отправьте частями")
        ctype = up.content_type or ""
        ups.append((name, data, ctype if "/" in ctype and ctype != "application/octet-stream"
                    else mimetypes.guess_type(name)[0] or "application/octet-stream"))
    return by_path, ups


def _json_list(text: str, what: str) -> list:
    try:
        v = json.loads(text or "[]")
    except (ValueError, TypeError):
        raise HTTPException(400, f"{what}: не разобрано") from None
    if not isinstance(v, list):
        raise HTTPException(400, f"{what}: ожидался список")
    return v


@app.post("/api/clients/{client_id}/tenders/{record_id}/requests/reply")
async def api_requests_reply(client_id: str, record_id: int, folder: str = "", key: str = Form(""),
                             to: str = Form(""), body: str = Form(""), box_id: str = Form(""), paths: str = Form(""),
                             files: list[UploadFile] | None = File(None)):
    """Ответить поставщику (форма): key, to, body, box_id? — с ящика, с которого ушёл запрос. Вложения (0.46.0):
    paths — JSON-список файлов папки конкурса (ТЗ, чертежи), files — файлы с компьютера."""
    client = get_client(client_id)
    internal = await _internal_of(client, record_id)
    rels = [str(x) for x in _json_list(paths, "список файлов папки конкурса")]
    by_path, ups = await _read_attachments(client, folder, rels, files)
    attach = [by_path[r] for r in dict.fromkeys(rels)] + ups
    res = await asyncio.to_thread(_thread_call, supplier_threads.reply, client, owner=mail.owner_key(),
                                  client_id=client.id, internal=internal, key=key, to=to, body=body,
                                  box_id=box_id or None, attachments=attach)
    if not res["ok"]:
        raise HTTPException(400, "не отправлено: " + res["error"])
    return {**res, **_thread_call(supplier_threads.messages, client, client.id, internal, key),
            "threads": supplier_threads.threads(client.id, internal)}


@app.post("/api/clients/{client_id}/tenders/{record_id}/requests/done")
async def api_requests_done(client_id: str, record_id: int, folder: str = "", data: dict = Body(...)):
    """«Ответ не нужен»: письма поставщика до этой минуты больше не ждут ответа."""
    client = get_client(client_id)
    internal = await _internal_of(client, record_id)
    supplier_threads.mark_done(client.id, internal, str(data.get("key") or ""), mail.owner_key())
    return {"threads": supplier_threads.threads(client.id, internal)}


@app.post("/api/clients/{client_id}/tenders/{record_id}/requests/email")
def api_requests_email(client_id: str, record_id: int, data: dict = Body(...)):
    """Запомнить адрес почты поставщика (без отправки)."""
    client = get_client(client_id)
    addrs = _mail_call(supplier_requests.parse_addresses, data.get("email"))
    supplier_requests.remember_email(client.id, client.nocodb.base_id, str(data.get("supplier_id") or ""),
                                     str(data.get("supplier_name") or ""), ", ".join(addrs), mail.owner_key())
    return {"ok": True, "email": ", ".join(addrs)}


# ---------- документы конкурса (папка в Dropbox) ----------

TENDERS_DISPLAY = os.environ.get("TENDERS_DISPLAY", "Dropbox\\Агент")
# После загрузки документов через сайт сразу запускать анализ (ИИ, платно) и запись в NocoDB.
AUTO_ANALYZE = os.environ.get("AUTO_ANALYZE", "1").strip() not in ("0", "false", "no", "")
AUTO_PRICES = os.environ.get("AUTO_PRICES", "1").strip() not in ("0", "false", "no", "")
NOCODB_WRITE = os.environ.get("NOCODB_WRITE", "1").strip() not in ("0", "false", "no", "")
STATUS_LABELS = {
    "ok": "текст извлечён", "ocr": "распознан", "empty": "текста нет", "skipped": "пропущен",
    "error": "ошибка", "archive": "архив", "pending": "ждёт обработки",
}


@app.get("/api/clients/{client_id}/docs")
def api_docs(client_id: str, folder: str):
    """Файлы конкурса со статусами обработки и последняя задача обработки."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    rows = db.doc_rows(client.id, folder)
    files = []
    for path in walk_docs(base):
        rel = path.relative_to(base).as_posix()
        r = rows.get(rel)
        is_archive = path.name.lower().endswith(ARCHIVE_EXT)
        status = r["status"] if r else "pending"
        files.append({
            "path": rel,
            "name": fix_path(rel),
            "size": path.stat().st_size,
            "kind": (r or {}).get("kind") or ("archive" if is_archive else ""),
            "status": status,
            "status_label": STATUS_LABELS.get(status, status),
            "pages": (r or {}).get("pages") or 0,
            "ocr_pages": (r or {}).get("ocr_pages") or 0,
            "chars": (r or {}).get("chars") or 0,
            "flags": (r or {}).get("flags") or "",
            "error": (r or {}).get("error") or "",
            "has_text": bool((r or {}).get("text_path")),
        })
    job = job_view(db.latest_job(client.id, folder))
    result = load_result(base)
    return {
        "folder": folder,
        "display_path": f"{TENDERS_DISPLAY}\\{client.tenders_folder}\\{folder}",
        "targets": DOC_SUBFOLDERS,
        # Конкурс уже разобран (0.9.0): новые файлы — изменения / разъяснения, по умолчанию в «Изменения <сегодня>».
        "has_analysis": bool(result and result.get("fields")),
        "changes_target": {"value": changes.UPLOAD_TARGET, "folder": changes.folder_name_for(_today())},
        "files": files,
        "job": job,
    }


def _today() -> str:
    from datetime import datetime
    return datetime.now(MSK).strftime("%d.%m.%Y")


def _changes_flow(client: Client, folder: str, base: Path) -> bool:
    """Новые документы — изменения уже разобранного конкурса (или анализ ещё идёт: разбор сравнит с его итогом)."""
    result = load_result(base)
    return bool(result and result.get("fields")) or bool(db.active_job(client.id, folder, "analyze"))


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(2, 1000):
        candidate = path.with_name(f"{path.stem} ({i}){path.suffix}")
        if not candidate.exists():
            return candidate
    raise FolderError("слишком много файлов с одинаковым именем")


def _entity(client: Client, entity: str | None) -> str:
    """Юр. лицо, выбранное на странице (0.19.0): с его промтами (админ-панель) пойдут задача и её цепочка.
    Пустое или чужое клиенту — промты клиента."""
    return entity if entity and client.entity(entity) else ""


def _with_entity(params: dict | None, client: Client, entity: str | None) -> dict | None:
    e = _entity(client, entity)
    return {**(params or {}), "entity": e} if e else params


@app.post("/api/clients/{client_id}/docs/upload")
async def api_upload(client_id: str, folder: str, target: str = DOC_SUBFOLDERS[0],
                     files: list[UploadFile] = File(...), entity: str = ""):
    """Загрузка файлов в подпапку конкурса и постановка обработки в очередь."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    if target == changes.UPLOAD_TARGET:
        target = changes.folder_name_for(_today())         # «Изменения 04.11.2026» — дозагрузка в разобранный конкурс
    elif target not in DOC_SUBFOLDERS:
        raise FolderError(f"нельзя загружать в «{target}»")
    dest_dir = base / target
    dest_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    for upload in files:
        name = safe_name(Path(upload.filename or "").name) or "файл"
        dest = _unique(dest_dir / name)
        with open(dest, "wb") as out:
            while chunk := await upload.read(1 << 20):
                out.write(chunk)
        saved.append(fix_path(dest.relative_to(base).as_posix()))
    # Загрузка через сайт — полный автомат: подготовка документов, затем анализ и запись в NocoDB. Конкурс уже
    # разобран — вместо повторного анализа разбор изменений: что поменялось, обновить данные, комментарии (0.9.0).
    is_changes = _changes_flow(client, folder, base)
    params = None
    if AUTO_ANALYZE:
        user = access.current_user() or {}
        params = {"changes": True, "by": user.get("login") or ""} if is_changes else {"analyze": True}
    job_id = db.enqueue(client.id, folder, "prepare", _with_entity(params, client, entity))
    return {"saved": saved, "job_id": job_id, "auto_analyze": AUTO_ANALYZE, "changes": is_changes,
            "target": target}


@app.post("/api/clients/{client_id}/docs/process")
def api_process(client_id: str, folder: str):
    """Запустить подготовку документов заново (обработаются только новые и изменённые файлы)."""
    client = get_client(client_id)
    folder_path(client, folder)
    return {"job_id": db.enqueue(client.id, folder, "prepare")}


@app.get("/api/clients/{client_id}/docs/text", response_class=PlainTextResponse)
def api_doc_text(client_id: str, folder: str, path: str):
    """Извлечённый текст файла — для просмотра в браузере."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    row = db.doc_rows(client.id, folder).get(path)
    if not row or not row.get("text_path"):
        raise HTTPException(404, "текста для этого файла нет")
    return PlainTextResponse(inside(base, row["text_path"]).read_text(encoding="utf-8"))


def _file_block(rel: str) -> str | None:
    """Чей раздел этот файл папки конкурса (0.16.0): результаты в AIExtract — анализа, цен или заявки; прайсы
    поставщиков — цен. Выключенный сотруднику раздел не отдаёт свои файлы и через «скачать файл»."""
    parts = [x for x in fix_path(rel).replace("\\", "/").split("/") if x]
    if not parts:
        return None
    top = parts[0].lower()
    if re.search(r"прайс", top):
        return "prices"
    if top != "aiextract":
        return None
    rest = "/".join(parts[1:]).lower()
    if rest.startswith(("заявка", "bid", "history/заявка", "поставщикам")):
        return "bid"
    if rest.startswith(("prices", "цены_поиск", "pricelists", "_converted/pricelists")):
        return "prices"
    return "analysis"


@app.get("/api/clients/{client_id}/docs/file")
def api_doc_file(client_id: str, folder: str, path: str):
    """Сам файл (скачать / открыть)."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    blk = _file_block(path)
    if blk and not access.block_on(blk):
        raise HTTPException(403, "этот файл — из раздела, который для вашей учётной записи выключен (админ-панель)")
    target = inside(base, path)
    if not target.is_file():
        raise HTTPException(404, "файл не найден")
    return FileResponse(target, filename=fix_path(path).split("/")[-1])


@app.post("/api/clients/{client_id}/folders")
def api_create_folder(client_id: str, data: dict = Body(...)):
    """Новый конкурс: папка «<номер> <заказчик и предмет>» по шаблону «К---»."""
    client = get_client(client_id)
    skipped: list[str] = []
    name = create_folder(client, str(data.get("number", "")), str(data.get("title", "")), skipped)
    return {"folder": name, "template_skipped": skipped}


# ---------- база поставщиков (0.34.0, app/supplier_base.py) ----------

def _base_call_error(exc: Exception) -> HTTPException:
    if isinstance(exc, supplier_base.BaseError):
        return HTTPException(exc.status, str(exc))
    return HTTPException(502, f"NocoDB: {exc}")


@app.get("/api/clients/{client_id}/suppliers")
async def api_suppliers(client_id: str, fresh: bool = False):
    return await supplier_base.listing(get_client(client_id), fresh)


@app.post("/api/clients/{client_id}/suppliers")
async def api_supplier_add(client_id: str, data: dict = Body(...)):
    try:
        return await supplier_base.add(get_client(client_id), data.get("values") or {}, bool(data.get("confirm")))
    except (supplier_base.BaseError, NocoError, RuntimeError) as exc:
        raise _base_call_error(exc) from exc


@app.get("/api/clients/{client_id}/suppliers/{rid}")
async def api_supplier_one(client_id: str, rid: int):
    try:
        return await supplier_base.one(get_client(client_id), str(rid))
    except (supplier_base.BaseError, NocoError, RuntimeError) as exc:
        raise _base_call_error(exc) from exc


@app.post("/api/clients/{client_id}/suppliers/{rid}")
async def api_supplier_edit(client_id: str, rid: int, data: dict = Body(...)):
    try:
        return await supplier_base.edit(get_client(client_id), str(rid), data.get("values") or {})
    except (supplier_base.BaseError, NocoError, RuntimeError) as exc:
        raise _base_call_error(exc) from exc


@app.post("/api/clients/{client_id}/suppliers/{rid}/status")
async def api_supplier_status(client_id: str, rid: int, data: dict = Body(...)):
    try:
        return await supplier_base.set_off(get_client(client_id), str(rid), bool(data.get("off")))
    except (supplier_base.BaseError, NocoError, RuntimeError) as exc:
        raise _base_call_error(exc) from exc


@app.post("/api/clients/{client_id}/suppliers/{rid}/delete")
async def api_supplier_delete(client_id: str, rid: int):
    try:
        return await supplier_base.delete(get_client(client_id), str(rid))
    except (supplier_base.BaseError, NocoError, RuntimeError) as exc:
        raise _base_call_error(exc) from exc


@app.post("/api/clients/{client_id}/rename")
async def api_rename_tender(client_id: str, data: dict = Body(...)):
    """Сменить внутренний номер конкурса (0.34.0): папка, «Внутренний номер» реестра NocoDB, таблица спецификации,
    база сайта. data: {tender: Id записи реестра или «f:<папка>», number: «К950»}."""
    client = get_client(client_id)
    tid = str(data.get("tender") or "")
    folders = list_folders(client)
    folder, internal = None, None
    if tid.startswith("f:"):
        folder = tid[2:]
        if not any(f["name"] == folder for f in folders):
            raise HTTPException(404, "папка конкурса не найдена")
    elif tid.isdigit():
        try:
            record = await NocoClient(client.nocodb).record(client.nocodb.registry_table_id, int(tid), fresh=True)
        except NocoError as exc:
            raise HTTPException(502, str(exc))
        internal = norm_number(clean(record.get(F_INTERNAL)))
        if not internal:
            raise HTTPException(400, "у записи реестра нет внутреннего номера — его можно вписать в NocoDB")
        folder = _folders_by_number(folders).get(internal)
    else:
        raise HTTPException(400, "не выбран конкурс")
    try:
        res = await asyncio.to_thread(tender_rename.rename, client, folder=folder, internal=internal,
                                      new_number=str(data.get("number") or ""))
    except tender_rename.RenameError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except (NocoError, RuntimeError) as exc:
        raise HTTPException(502, f"номер не изменён: {exc}") from exc
    res["tender"] = tid if tid.isdigit() else "f:" + (res["folder"] or "")
    return res


# ---------- анализ документов (ИИ) ----------

def _docs_fingerprint(client_id: str, folder: str) -> tuple[str, int]:
    """Отпечаток набора документов с текстом (как corpus_hash анализа, но без чтения файлов)."""
    rows = [r for r in db.doc_rows(client_id, folder).values()
            if r.get("status") in TEXT_STATUSES and r.get("text_path")]
    h = hashlib.sha256()
    for r in sorted(rows, key=lambda x: x["rel_path"]):
        h.update(f"{r['rel_path']}\0{r.get('sha256') or ''}\n".encode("utf-8"))
    return h.hexdigest(), len(rows)


@app.get("/api/clients/{client_id}/analysis")
def api_analysis(client_id: str, folder: str):
    """Результат анализа (AIExtract/analysis.json) и последняя задача анализа / записи в NocoDB."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    result = load_result(base)
    fingerprint, docs_with_text = _docs_fingerprint(client.id, folder)
    job = job_view(db.latest_job(client.id, folder, ("analyze", "noco", "changes", "noco_changes")))
    if result and result.get("usage"):
        result["usage"].pop("calls", None)  # подробный журнал вызовов — только в файле
    return {
        "result": result,
        "job": job,
        "docs_with_text": docs_with_text,
        "stale": bool(result) and result.get("corpus_hash") != fingerprint,
        # Изменения документации (0.9.0): журнал разборов и документы, появившиеся после анализа.
        "changes": list(reversed(changes.load_log(base)["sets"])) if result else [],
        "new_docs": changes.new_doc_names(client.id, folder, result),
        "changes_active": bool(db.active_job(client.id, folder, "changes")),
        "changes_write_active": bool(db.active_job(client.id, folder, "noco_changes")),
        "prepare_active": bool(db.active_job(client.id, folder, "prepare")),
        "auto_analyze": AUTO_ANALYZE,
        "auto_prices": AUTO_PRICES,
        "nocodb_write": NOCODB_WRITE,
        "models": ANALYSIS_MODELS,
        "default_model": CLAUDE_MODEL,
    }


@app.post("/api/clients/{client_id}/analysis/run")
def api_analysis_run(client_id: str, folder: str, model: str | None = None, entity: str = ""):
    """Запустить анализ документов (ИИ) — после него результат записывается в NocoDB."""
    client = get_client(client_id)
    folder_path(client, folder)
    if db.active_job(client.id, folder, "prices"):
        raise HTTPException(409, "идёт поиск цен по этому конкурсу — дождитесь его окончания")
    running = db.active_job(client.id, folder, "analyze")
    if running:       # уже идёт (запущен из другой вкладки или раньше) — второй анализ не ставим
        return {"job_id": running["id"], "already": True}
    if not access.is_admin():
        model = None          # сотрудник модель не выбирает — настройка сайта
    params = {"model": model} if model in ANALYSIS_MODELS else {}
    params = _with_entity(params, client, entity) or {}
    if db.active_job(client.id, folder, "prepare"):
        # Документы ещё готовятся — анализ встанет в очередь сразу после подготовки.
        return {"job_id": db.enqueue(client.id, folder, "prepare", {"analyze": True, **params}), "after_prepare": True}
    return {"job_id": db.enqueue(client.id, folder, "analyze", params)}


@app.post("/api/clients/{client_id}/analysis/changes/run")
def api_changes_run(client_id: str, folder: str, entity: str = ""):
    """Разобрать документы, появившиеся после анализа: что изменилось, обновить данные, комментарии (0.9.0)."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    result = load_result(base)
    if not (result and result.get("fields")):
        raise HTTPException(400, "анализа ещё нет — запустите анализ, новые документы войдут в него")
    running = db.active_job(client.id, folder, "changes")
    if running:
        return {"job_id": running["id"], "already": True}
    user = access.current_user() or {}
    # Сначала подготовка (обрабатывает только новые и изменённые файлы — секунды): файлы могли положить в папку
    # вручную, мимо сайта; разбор изменений встанет следом.
    params = _with_entity({"changes": True, "by": user.get("login") or ""}, client, entity)
    return {"job_id": db.enqueue(client.id, folder, "prepare", params), "after_prepare": True}


@app.post("/api/clients/{client_id}/analysis/changes/write")
def api_changes_write(client_id: str, folder: str, change: str):
    """Записать изменения (один разбор) в NocoDB: только изменённые поля и строки спецификации."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    user = access.current_user() or {}
    try:
        changes.request_write(base, change, user.get("login") or "")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"job_id": db.enqueue(client.id, folder, "noco_changes")}


@app.post("/api/clients/{client_id}/analysis/save")
def api_analysis_save(client_id: str, folder: str, force: bool = False):
    """Записать готовый анализ в NocoDB (force — несмотря на найденную запись-двойник / чужую запись)."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    if not load_result(base):
        raise HTTPException(400, "анализа этого конкурса ещё нет")
    running = db.active_job(client.id, folder, "noco")
    if running and running["status"] == "running":
        return {"job_id": running["id"], "already": True}
    return {"job_id": db.enqueue(client.id, folder, "noco", {"force": bool(force)})}


# ---------- обработчик: что выполняется и что ждёт ----------

@app.get("/api/clients/{client_id}/jobs")
def api_jobs(client_id: str):
    """Состояние обработчика: жива ли каждая очередь, что она выполняет, что ждёт; недавно законченные задачи."""
    client = get_client(client_id)
    now = time.time()
    lanes = db.lanes_state()
    active = db.active_jobs()
    out_lanes = []
    for lane in ("docs", "nocodb", "prices", "pricelists", "bid"):
        beat = lanes.get(lane) or {}
        running = next((a for a in active if a["status"] == "running" and db.LANES.get(a["kind"], "docs") == lane), None)
        out_lanes.append({"lane": lane, "title": db.LANE_TITLES[lane],
                          "alive": bool(beat.get("at") and now - beat["at"] < ALIVE_SECONDS),
                          "seen": round(now - beat["at"]) if beat.get("at") else None,
                          "job": job_view(running, lanes, active)})
    mine = [a for a in active if a["client_id"] == client.id]
    return {"now": now, "lanes": out_lanes,
            "active": [job_view(a, lanes, active) for a in mine],
            "recent": [job_view(r, lanes, active) for r in db.recent_jobs(client.id)]}


def _own_job(client: Client, job_id: int) -> dict:
    job = db.get_job(job_id)
    if not job or job["client_id"] != client.id:
        raise HTTPException(404, "задача не найдена")
    return job


STOP_TEXT = {"canceled": "задача отменена", "paused": "задача приостановлена",
             "stopping": "задача остановится на ближайшем шаге (обычно за несколько секунд)",
             "finished": "задача уже закончилась", "missing": "задача не найдена"}


@app.post("/api/clients/{client_id}/jobs/{job_id}/cancel")
def api_job_cancel(client_id: str, job_id: int):
    """Отменить задачу: ждущую — сразу, выполняющуюся — на ближайшем шаге."""
    client = get_client(client_id)
    _own_job(client, job_id)
    res = db.request_stop(job_id, "cancel")
    return {"result": res, "text": STOP_TEXT[res], "job": job_view(db.get_job(job_id))}


@app.post("/api/clients/{client_id}/jobs/{job_id}/pause")
def api_job_pause(client_id: str, job_id: int):
    """Приостановить задачу (её очередь берёт следующую). «Продолжить» — снова в очередь, на прежнее место."""
    client = get_client(client_id)
    _own_job(client, job_id)
    res = db.request_stop(job_id, "pause")
    return {"result": res, "text": STOP_TEXT[res], "job": job_view(db.get_job(job_id))}


@app.post("/api/clients/{client_id}/jobs/{job_id}/resume")
def api_job_resume(client_id: str, job_id: int):
    """Продолжить приостановленную задачу или передумать останавливать выполняющуюся."""
    client = get_client(client_id)
    job = _own_job(client, job_id)
    if job["status"] == "paused":
        # Пока задача стояла на паузе, такую же могли запустить заново кнопкой — тогда вторую не ставим.
        twin = db.active_job(client.id, job["folder"], job["kind"])
        if twin and twin["id"] != job_id:
            db.request_stop(job_id, "cancel")
            return {"result": "replaced", "text": "такая задача уже стоит в очереди или идёт — приостановленная отменена",
                    "job": job_view(db.get_job(twin["id"]))}
    res = db.resume(job_id)
    text = {"queued": "задача снова в очереди", "running": "задача продолжает работу",
            "finished": "задача уже закончилась", "missing": "задача не найдена"}[res]
    return {"result": res, "text": text, "job": job_view(db.get_job(job_id))}


# ---------- поиск цен ----------

@app.get("/api/clients/{client_id}/prices")
def api_prices(client_id: str, folder: str):
    """Отчёт поиска цен (AIExtract/prices.json), последняя задача поиска, оценка стоимости следующего поиска."""
    from .prices import run as prices
    client = get_client(client_id)
    base = folder_path(client, folder)
    result = load_result(base)
    report = prices.load_report(base)
    job = job_view(db.latest_job(client.id, folder, ("prices", "noco_prices")))
    if report:
        for g in report.get("groups") or []:
            cands = g.pop("candidates", []) or []
            g["checked"] = sum(1 for c in cands if c.get("opened"))
            g["found"] = len(cands)
    has_analysis = bool(result and result.get("positions"))
    # Без анализа на сайте позиции — из спецификации NocoDB (0.14.0): сколько их — по прочитанной «Всеми ценами»
    # спецификации (None — ещё не прочитана; кнопка всё равно доступна, сайт проверит при запуске).
    spec = None if has_analysis else price_summary.cached_spec(client, folder)
    spec_positions = None if spec is None else prices.positions_from_spec(spec)
    if has_analysis:
        positions = result["positions"]
    else:
        positions = (report or {}).get("positions") or spec_positions or []
    return {
        "report": report,
        "job": job,
        "has_analysis": has_analysis,
        "noco_positions": None if spec_positions is None else len(spec_positions),
        "positions": [{k: r.get(k) for k in ("№", "Наименование позиции", "Марка/модель", "Кол-во", "Ед. изм.",
                                              "Стоимость НМЦ")} for r in positions],
        "stale": bool(report and result and (result.get("analyzed_at") or 0) > (report.get("at") or 0)),
        "analysis_active": bool(db.active_job(client.id, folder, "analyze") or db.active_job(client.id, folder, "prepare")),
        "analysis_pending": _analysis_pending(client.id, folder),
        "noco_active": bool(db.active_job(client.id, folder, "noco") or db.active_job(client.id, folder, "noco_prices")),
        "estimate": prices.estimate({"positions": positions}) if positions else None,
        "auto_prices": AUTO_PRICES,
        "settings": prices.settings(),
    }


def _analysis_pending(client_id: str, folder: str) -> bool:
    """Позиции вот-вот изменятся: идёт анализ или подготовка, после которой будет анализ."""
    if db.active_job(client_id, folder, "analyze"):
        return True
    prep = db.active_job(client_id, folder, "prepare")
    return bool(prep and db.job_params(prep).get("analyze"))


@app.post("/api/clients/{client_id}/prices/run")
async def api_prices_run(client_id: str, folder: str, urgent: bool = False, abroad: bool = True, engine: str = "",
                         entity: str = ""):
    """Запустить поиск цен — в любой момент (0.14.0, пользователь 04.11.2026: «искать цены всегда, даже если они были
    извлечены ранее»). Позиции — из анализа на сайте, а без него — из спецификации NocoDB. Идёт анализ — поиск
    запустится сам сразу после него (AUTO_PRICES). engine — deepseek / yandex / both (чем искать по России)."""
    from .prices import run as prices
    client = get_client(client_id)
    base = folder_path(client, folder)
    running = db.active_job(client.id, folder, "prices")
    if running:       # уже идёт (из другой вкладки или сам после анализа) — второй поиск не ставим
        return {"job_id": running["id"], "already": True}
    if _analysis_pending(client.id, folder):
        if AUTO_PRICES:
            return {"after_analysis": True}
        raise HTTPException(409, "идёт анализ документов — позиции ещё меняются; поиск цен можно запустить после него")
    result = load_result(base)
    if not (result and result.get("positions")):
        spec, err = await price_summary.read_spec(client, folder)
        if not prices.positions_from_spec(spec):
            raise HTTPException(400, "позиций нет: анализа документов на сайте нет, а в спецификации NocoDB этого "
                                     "конкурса нет строк с наименованием" + (f" ({err})" if err else ""))
    params = {"urgent": bool(urgent), "abroad": bool(abroad)}
    if not (result and result.get("positions")):
        params["source"] = "nocodb"                           # для журнала и страницы; позиции обработчик прочитает сам
    if engine in prices.ENGINES and access.is_admin():      # сотрудник поисковик не выбирает
        params["engine"] = engine
    return {"job_id": db.enqueue(client.id, folder, "prices", _with_entity(params, client, entity))}


# ---------- прайсы, КП и счета поставщиков (0.8.0, app/pricelists.py) ----------

def _pricelist_job_views(client: Client, folder: str) -> dict:
    return {"job": job_view(db.latest_job(client.id, folder, ("pricelist",))),
            "write_job": job_view(db.latest_job(client.id, folder, ("noco_purch",)))}


@app.get("/api/clients/{client_id}/pricelists")
def api_pricelists(client_id: str, folder: str):
    """Загруженные прайсы конкурса: разбор, найденные позиции и цены, запись в NocoDB."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    result = load_result(base) or {}
    return {"files": pricelists.with_vat(pricelists.load(base)["files"]), "has_analysis": bool(result.get("positions")),
            "positions": len(result.get("positions") or []), "extensions": sorted(pricelists.EXTENSIONS),
            "model": pricelists.MODEL, **_pricelist_job_views(client, folder)}


@app.post("/api/clients/{client_id}/pricelists/upload")
async def api_pricelists_upload(client_id: str, folder: str, files: list[UploadFile] = File(...), entity: str = ""):
    """Прайс / КП / счёт поставщика из чата: в «Прайсы, счета, КП» конкурса и в очередь на разбор."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    dest_dir = pricelists.price_dir(base)
    saved = []
    for upload in files:
        name = safe_name(Path(upload.filename or "").name) or "прайс"
        if Path(name).suffix.lower() not in pricelists.EXTENSIONS:
            raise HTTPException(400, f"«{name}»: такие файлы не читаются — нужен Excel, Word, PDF или картинка")
        dest = _unique(dest_dir / name)
        size = 0
        with open(dest, "wb") as out:
            while chunk := await upload.read(1 << 20):
                size += len(chunk)
                if size > pricelists.MAX_FILE_MB * 1024 * 1024:
                    out.close()
                    dest.unlink(missing_ok=True)
                    raise HTTPException(400, f"«{name}»: файл больше {pricelists.MAX_FILE_MB} МБ")
                out.write(chunk)
        saved.append(dest.relative_to(base).as_posix())
    user = access.current_user()
    added = pricelists.add_files(base, saved, (user or {}).get("login", ""))
    job_id = db.enqueue(client.id, folder, "pricelist", _with_entity(None, client, entity))
    return {"files": added, "job_id": job_id}


# ---------- предложения поставщиков: сравнение перед записью в NocoDB (0.29.0) ----------

def _offers_ctx(client_id: str, folder: str):
    client = get_client(client_id)
    base = folder_path(client, folder)
    user = access.current_user()
    return client, base, (user or {}).get("login", "")


def _offers_call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except ValueError as exc:                       # OfferError и ошибки request_write
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/clients/{client_id}/offers")
async def api_offers(client_id: str, folder: str):
    """Таблица «Предложения поставщиков»: позиции × поставщики, лучшие цены, комментарии, что уже в NocoDB."""
    client, base, _ = _offers_ctx(client_id, folder)
    positions, source = await asyncio.to_thread(pricelists.tender_positions, client.id, folder, base)
    data = await asyncio.to_thread(offers.build, base, positions)
    user = access.current_user()
    return {**data, "positions_source": source,
            "can_write": access.can(user, "offers") if access.LOGIN_REQUIRED else True,
            "can_comment": access.can(user, "purchase") if access.LOGIN_REQUIRED else True,
            "me": (user or {}).get("login", ""),
            "noco_job": job_view(db.active_job(client.id, folder, "noco_purch"))}


@app.post("/api/clients/{client_id}/offers/select")
def api_offers_select(client_id: str, folder: str, data: dict = Body(...)):
    client, base, by = _offers_ctx(client_id, folder)
    return {"changed": _offers_call(offers.select, base, list(data.get("cells") or []), by)}


@app.post("/api/clients/{client_id}/offers/confirm")
def api_offers_confirm(client_id: str, folder: str, data: dict = Body(...)):
    client, base, by = _offers_ctx(client_id, folder)
    if isinstance(data.get("items"), list):          # 0.49.6: несколько позиций сразу
        n = _offers_call(offers.confirm_many, base, data["items"], bool(data.get("confirmed")), by)
        return {"ok": True, "changed": n}
    _offers_call(offers.confirm, base, str(data.get("file") or ""), str(data.get("pos") or ""),
                 bool(data.get("confirmed")), by)
    return {"ok": True}


@app.post("/api/clients/{client_id}/offers/best")
async def api_offers_best(client_id: str, folder: str):
    client, base, by = _offers_ctx(client_id, folder)
    positions, _ = await asyncio.to_thread(pricelists.tender_positions, client.id, folder, base)
    return {"changed": _offers_call(offers.select_best, base, positions, by)}


@app.post("/api/clients/{client_id}/offers/price")
def api_offers_price(client_id: str, folder: str, data: dict = Body(...)):
    client, base, by = _offers_ctx(client_id, folder)
    _offers_call(offers.edit_price, base, str(data.get("file") or ""), str(data.get("pos") or ""), data.get("price_rub"), by)
    return {"ok": True}


# ---------- шаблоны писем поставщикам (0.45.0) ----------

def _tpl_call(fn, *args):
    try:
        return fn(*args)
    except mail_templates.TemplateError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/clients/{client_id}/mail-templates")
def api_mail_templates(client_id: str):
    client = get_client(client_id)
    return {"templates": mail_templates.listing(client.id), "marks": mail_templates.MARKS,
            "required": list(mail_templates.REQUIRED)}


@app.post("/api/clients/{client_id}/mail-templates/save")
def api_mail_templates_save(client_id: str, data: dict = Body(...)):
    client = get_client(client_id)
    by = (access.current_user() or {}).get("login", "")
    return {"template": _tpl_call(mail_templates.save, client.id, data, by),
            "templates": mail_templates.listing(client.id)}


@app.post("/api/clients/{client_id}/mail-templates/delete")
def api_mail_templates_delete(client_id: str, data: dict = Body(...)):
    client = get_client(client_id)
    by = (access.current_user() or {}).get("login", "")
    _tpl_call(mail_templates.delete, client.id, str(data.get("id") or ""), by)
    return {"templates": mail_templates.listing(client.id)}


@app.post("/api/clients/{client_id}/offers/supplier")
def api_offers_supplier(client_id: str, folder: str, data: dict = Body(...)):
    """Исправить поставщика колонки (0.44.8): {key, name, inn} — все его документы."""
    client, base, by = _offers_ctx(client_id, folder)
    return _offers_call(offers.rename_supplier, base, str(data.get("key") or ""), str(data.get("name") or ""),
                        str(data.get("inn") or ""), by, pricelists.own_entities(client.id))


@app.post("/api/clients/{client_id}/pricelists/supplier")
def api_pricelists_supplier(client_id: str, folder: str, data: dict = Body(...)):
    """Исправить поставщика одного документа (0.44.8): {file, name, inn}."""
    client, base, by = _offers_ctx(client_id, folder)
    n = _offers_call(pricelists.rename_supplier, base, [str(data.get("file") or "")], str(data.get("name") or ""),
                     str(data.get("inn") or ""), by, pricelists.own_entities(client.id))
    return {"ok": True, "files": n}


@app.post("/api/clients/{client_id}/pricelists/vat")
def api_pricelists_vat(client_id: str, folder: str, data: dict = Body(...)):
    """НДС предложения вручную (0.52.0): {items: [{file} | {file, pos}], vat: «с НДС» | «без НДС» | «НДС не облагается»
    | "" (вернуть найденное в документе), rate: 22 | "", all_positions: true — и у всех позиций документа}."""
    client, base, by = _offers_ctx(client_id, folder)
    items = [x for x in (data.get("items") or []) if isinstance(x, dict)][:2000]
    n = _offers_call(pricelists.set_vat, base, items, data.get("vat"), data.get("rate"), by, bool(data.get("all_positions")))
    return {"ok": True, "changed": n}


@app.post("/api/clients/{client_id}/offers/comment")
def api_offers_comment(client_id: str, folder: str, data: dict = Body(...)):
    client, base, by = _offers_ctx(client_id, folder)
    return {"comment": _offers_call(offers.comment, base, str(data.get("target") or ""), str(data.get("text") or ""), by)}


@app.post("/api/clients/{client_id}/offers/comment/delete")
def api_offers_comment_delete(client_id: str, folder: str, data: dict = Body(...)):
    client, base, by = _offers_ctx(client_id, folder)
    _offers_call(offers.delete_comment, base, str(data.get("id") or ""), by, admin=access.is_admin())
    return {"ok": True}


@app.post("/api/clients/{client_id}/offers/manual")
async def api_offers_manual(client_id: str, folder: str, data: dict = Body(...)):
    """Цена вручную (0.42.0): {pos, supplier, price_rub, vat, note} — «Ввод вручную — <поставщик>», сразу к записи."""
    client, base, by = _offers_ctx(client_id, folder)
    positions, _ = await asyncio.to_thread(pricelists.tender_positions, client.id, folder, base)
    fid = _offers_call(offers.add_manual, base, positions, str(data.get("pos") or ""), str(data.get("supplier") or ""),
                       data.get("price_rub"), str(data.get("vat") or ""), str(data.get("note") or ""), by,
                       data.get("rate"))
    return {"file": fid}


@app.post("/api/clients/{client_id}/offers/manual/remove")
def api_offers_manual_remove(client_id: str, folder: str, data: dict = Body(...)):
    client, base, by = _offers_ctx(client_id, folder)
    _offers_call(offers.remove_manual, base, str(data.get("file") or ""), str(data.get("pos") or ""), by)
    return {"ok": True}


@app.post("/api/clients/{client_id}/offers/position")
def api_offers_position(client_id: str, folder: str, data: dict = Body(...)):
    """Бренд / страна позиции на сайте (0.42.0): {pos, maker?, country?}; null — убрать правку. В NocoDB — кнопкой записи."""
    client, base, by = _offers_ctx(client_id, folder)
    fields = {k: data[k] for k in ("maker", "country") if k in data}
    _offers_call(offers.edit_position, base, str(data.get("pos") or ""), fields, by)
    return {"ok": True}


@app.post("/api/clients/{client_id}/offers/write")
async def api_offers_write(client_id: str, folder: str):
    """Отмеченные цены → «Отдел закупок» спецификации NocoDB (до 10 на позицию), задачей «noco_purch»."""
    client, base, by = _offers_ctx(client_id, folder)
    positions, _ = await asyncio.to_thread(pricelists.tender_positions, client.id, folder, base)
    res = _offers_call(offers.write, base, positions, by)
    res["job_id"] = db.enqueue(client.id, folder, "noco_purch")
    return res


# ---------- заказы поставщикам (0.55.0) ----------

def _order_call(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except (orders.OrderError, mail.MailError, supplier_requests.RequestError, supplier_threads.ThreadError) as exc:
        raise HTTPException(400, str(exc)) from exc


async def _order_ctx(client_id: str, record_id: int, folder: str) -> tuple:
    client, base, by = _offers_ctx(client_id, folder)
    if record_id:
        return client, base, by, await _internal_of(client, record_id)
    # 0.55.3: конкурс открыт папкой, записи в NocoDB нет (К950) — номер из имени папки. Запись появится позже — заказы
    # останутся при ней: они привязаны к номеру.
    internal = norm_number(folder)
    if not internal:
        raise HTTPException(400, "в имени папки нет номера конкурса (К…) — заказ не к чему привязать")
    return client, base, by, internal


def _requisites(client: Client, entity: str) -> tuple[str, bytes, str] | None:
    path, _ = mail_templates.requisites_file(client, _entity(client, entity) or None)
    if not path or not path.is_file():
        return None
    return path.name, path.read_bytes(), mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def _order_letter(client: Client, entity: str, data: dict) -> dict:
    """Общие поля письма заказа со страницы; реквизиты — карточка выбранного юр. лица."""
    req = None
    if data.get("with_requisites"):
        req = _requisites(client, entity)
        if not req:
            raise HTTPException(400, "карточки реквизитов нет в материалах юр. лица — снимите «приложить реквизиты»")
    try:
        box_id = int(data.get("box_id") or 0)
    except (TypeError, ValueError):
        box_id = 0
    if not box_id:
        raise HTTPException(400, "выберите почтовый ящик, с которого отправлять")
    return {"mode": str(data.get("mode") or ""), "to": str(data.get("to") or ""), "box_id": box_id, "requisites": req,
            "subject": str(data.get("subject") or ""), "body": str(data.get("body") or ""),
            "owner": mail.owner_key(), "user": access.current_user()}


@app.get("/api/clients/{client_id}/tenders/{record_id}/orders")
async def api_orders(client_id: str, record_id: int, folder: str):
    """Заказы конкурса со статусами; заодно отмечает пришедшие ответы поставщиков."""
    client, base, _, internal = await _order_ctx(client_id, record_id, folder)
    user = access.current_user()
    return {"orders": await asyncio.to_thread(orders.listing, client, client.id, internal, base),
            "can": access.can(user, "offers") if access.LOGIN_REQUIRED else True,
            "mail_poll": mail_inbox.POLL_MINUTES > 0, "planfix": planfix.enabled(client.id)}


@app.get("/api/clients/{client_id}/tenders/{record_id}/orders/draft")
async def api_order_draft(client_id: str, record_id: int, folder: str, supplier: str = "", order: int = 0, file: str = "",
                          mode: str = "", entity: str = ""):
    """Черновик письма: по поставщику из «Предложений» (supplier) или повторная просьба по заказу (order, mode)."""
    client, base, _, internal = await _order_ctx(client_id, record_id, folder)
    if access.LOGIN_REQUIRED and not access.can(access.current_user(), "offers"):
        raise HTTPException(403, "оформлять заказы может закупщик или администратор")
    owner, user = mail.owner_key(), access.current_user()

    def run():
        if order:
            return orders.again_draft(client_id=client.id, internal=internal, order_id=order, mode=mode, owner=owner, user=user)
        positions, _ = pricelists.tender_positions(client.id, folder, base)
        return orders.draft(client_id=client.id, base_id=client.nocodb.base_id, internal=internal, folder=base,
                            table=offers.build(base, positions), key=supplier, owner=owner, user=user, file=file)
    d = await asyncio.to_thread(_order_call, run)
    req = await asyncio.to_thread(_requisites, client, entity)
    return {**d, "requisites": req[0] if req else ""}


@app.post("/api/clients/{client_id}/tenders/{record_id}/orders")
async def api_order_create(client_id: str, record_id: int, folder: str, entity: str = "", data: dict = Body(...)):
    """«Оформить заказ»: письмо поставщику и запись заказа. Цены — из таблицы сайта, со страницы — № и количество."""
    client, base, by, internal = await _order_ctx(client_id, record_id, folder)
    letter = _order_letter(client, entity, data)
    wanted = [p for p in data.get("positions") or [] if isinstance(p, dict)]

    def run():
        positions, _ = pricelists.tender_positions(client.id, folder, base)
        return orders.create(client, base_id=client.nocodb.base_id, record_id=record_id or None, internal=internal,
                             folder_name=folder, folder=base, table=offers.build(base, positions),
                             key=str(data.get("supplier") or ""), wanted=wanted, by=by, repeat=bool(data.get("repeat")),
                             thread_key=None if data.get("thread") is None else str(data["thread"]),
                             **letter)
    return {"id": await asyncio.to_thread(_order_call, run)}


@app.post("/api/clients/{client_id}/tenders/{record_id}/orders/{order_id}/ask")
async def api_order_ask(client_id: str, record_id: int, order_id: int, folder: str, entity: str = "",
                        data: dict = Body(...)):
    client, _, by, internal = await _order_ctx(client_id, record_id, folder)
    letter = _order_letter(client, entity, data)
    await asyncio.to_thread(lambda: _order_call(orders.again, client, internal=internal, order_id=order_id, by=by, **letter))
    return {"ok": True}


@app.post("/api/clients/{client_id}/tenders/{record_id}/orders/{order_id}/invoice")
async def api_order_invoice(client_id: str, record_id: int, order_id: int, folder: str, data: dict = Body(...)):
    client, _, by, internal = await _order_ctx(client_id, record_id, folder)
    _order_call(orders.set_invoice, client.id, internal, order_id, str(data.get("path") or ""), by)
    return {"ok": True}


@app.post("/api/clients/{client_id}/tenders/{record_id}/orders/{order_id}/cancel")
async def api_order_cancel(client_id: str, record_id: int, order_id: int, folder: str):
    client, _, by, internal = await _order_ctx(client_id, record_id, folder)
    _order_call(orders.cancel, client.id, internal, order_id, by)
    return {"ok": True}


def _planfix_on(client: Client) -> None:
    if not planfix.enabled(client.id):
        raise HTTPException(400, "для этого клиента ПланФикс не подключён")


@app.get("/api/clients/{client_id}/tenders/{record_id}/orders/{order_id}/task")
async def api_order_task(client_id: str, record_id: int, order_id: int, folder: str):
    """Заготовка задачи «# заказ»: название, таблица товара, поля. Ссылка на проект и сотрудники — если есть ключ."""
    client, base, _, internal = await _order_ctx(client_id, record_id, folder)
    _planfix_on(client)
    d = _order_call(orders.task_draft, client.id, internal, order_id, base)
    d.update(internal=internal, project=None, users=[], planfix_error="")
    try:
        found = await planfix.load(internal)
        if found:
            d["project"] = {"id": found["project"]["id"], "name": found["project"].get("name") or internal}
            d["users"] = await planfix.users()
        else:
            d["planfix_error"] = f"в ПланФиксе нет проекта {internal}"
    except planfix.PlanfixError as exc:
        d["planfix_error"] = str(exc)
    return d


@app.post("/api/clients/{client_id}/tenders/{record_id}/orders/{order_id}/task")
async def api_order_task_link(client_id: str, record_id: int, order_id: int, folder: str, data: dict = Body(...)):
    """Задачу поставили вручную — запомнить номер."""
    client, _, by, internal = await _order_ctx(client_id, record_id, folder)
    _planfix_on(client)
    return {"task": _order_call(orders.link_task, client.id, internal, order_id, str(data.get("task") or ""), by)}


@app.post("/api/clients/{client_id}/tenders/{record_id}/orders/{order_id}/planfix")
async def api_order_planfix(client_id: str, record_id: int, order_id: int, folder: str, data: dict = Body(...)):
    """«Создать задачу в ПланФиксе» — только по кнопке закупщика."""
    client, base, by, internal = await _order_ctx(client_id, record_id, folder)
    _planfix_on(client)
    name = " ".join(str(data.get("name") or "").split())[:250]
    assigner = str(data.get("assigner") or "")
    if not name:
        raise HTTPException(400, "укажите название задачи")
    if assigner and not re.fullmatch(r"user:\d{1,9}", assigner):
        raise HTTPException(400, "постановщик не найден")
    values = data.get("fields") if isinstance(data.get("fields"), dict) else {}
    try:
        fields = planfix.order_fields(values)
    except planfix.PlanfixError as exc:
        raise HTTPException(400, str(exc)) from exc
    d = _order_call(orders.task_draft, client.id, internal, order_id, base)
    amount = pricelists.parse_price(data.get("amount")) if data.get("amount") not in (None, "") else d["sum"]
    if not amount or amount <= 0:
        raise HTTPException(400, "стоимость заказа — положительное число")
    invoice = None
    if d["invoice_file"] and data.get("with_invoice", True):
        path = inside(base, d["invoice_file"])
        if path.is_file():
            invoice = (path.name, path.read_bytes())
    o = _order_call(orders.planfix_begin, client.id, internal, order_id)
    made = None
    try:
        made = await planfix.create_order(internal, name=name, table=d["table"], amount=round(float(amount), 2), inn=d["inn"],
                                          fields=fields, assigner=assigner, invoice=invoice,
                                          idem=f"supplybro-order-{client.id}-{order_id}-{int(o['created_at'])}")
    except planfix.PlanfixError as exc:
        raise HTTPException(400, f"Задача не создана: {exc}") from exc
    finally:
        orders.planfix_end(order_id, made["id"] if made else None, by)
    return made


# ---------- база счетов (0.56.0) ----------

_inv_lock = asyncio.Lock()


def _inv_client(client_id: str) -> Client:
    client = get_client(client_id)
    if access.LOGIN_REQUIRED and not access.can(access.current_user(), "offers"):
        raise HTTPException(403, "счета видят закупщик и администраторы: в них суммы закупки")
    return client


def _inv_folders(client: Client) -> dict[str, str]:
    return {f["number"]: f["name"] for f in list_folders(client) if f["number"]}


async def _inv_sync(client: Client, fresh: bool) -> None:
    """Обновить базу: документы сайта — при каждом открытии, ПланФикс — не чаще раза в 10 минут. ПланФикс не ответил —
    показываем, что есть, и говорим об этом."""
    async with _inv_lock:                          # две вкладки сразу не загружают одно и то же дважды
        folders = await asyncio.to_thread(_inv_folders, client)
        if planfix.enabled(client.id) and (fresh or invoices.due(client.id)):
            try:
                tasks = await planfix.order_tasks(invoices.DAYS, invoices.ACTIVE_STAGES)
                await asyncio.to_thread(invoices.merge_planfix, client.id, tasks, folders)
                invoices.set_state(client.id, "")
            except planfix.PlanfixError as exc:
                invoices.set_state(client.id, str(exc))
        await asyncio.to_thread(lambda: invoices.merge_site(client.id, invoices.site_docs(client)))
        await asyncio.to_thread(invoices.tidy, client.id)


@app.get("/api/clients/{client_id}/invoices")
async def api_invoices(client_id: str, internal: str = "", fresh: bool = False):
    client = _inv_client(client_id)
    await _inv_sync(client, fresh)
    d = await asyncio.to_thread(invoices.listing, client.id, norm_number(internal) or internal)
    return {**d, "planfix": planfix.enabled(client.id), "days": invoices.DAYS, "manual_statuses": invoices.MANUAL_STATUSES}


@app.get("/api/clients/{client_id}/invoices/export")
def api_invoices_export(client_id: str, internal: str = ""):
    client = _inv_client(client_id)
    rows = invoices.listing(client.id, norm_number(internal) or internal)["rows"]
    name = f"Счета {internal}.xlsx" if internal else "Счета.xlsx"
    return StreamingResponse(iter([invoices.xlsx(rows)]),
                             media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


@app.post("/api/clients/{client_id}/invoices/save")
def api_invoices_save(client_id: str, data: dict = Body(...)):
    client = _inv_client(client_id)
    try:
        return {"id": invoices.save(client.id, data, (access.current_user() or {}).get("login", ""), _inv_folders(client))}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/clients/{client_id}/invoices/delete")
def api_invoices_delete(client_id: str, data: dict = Body(...)):
    client = _inv_client(client_id)
    try:
        invoices.delete(client.id, data.get("id") or 0)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@app.post("/api/clients/{client_id}/pricelists/write")
def api_pricelists_write(client_id: str, folder: str, data: dict = Body(...)):
    """«Записать в спецификацию»: отмеченные позиции прайса — в колонки «Отдел закупок» спецификации NocoDB."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    user = access.current_user()
    positions = [str(x) for x in (data.get("positions") or [])]
    try:
        entry = pricelists.request_write(base, str(data.get("file") or ""), positions, (user or {}).get("login", ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    job_id = db.enqueue(client.id, folder, "noco_purch")
    return {"file": entry, "job_id": job_id}


@app.post("/api/clients/{client_id}/pricelists/remove")
def api_pricelists_remove(client_id: str, folder: str, data: dict = Body(...)):
    """Убрать прайс из списка (файл остаётся в папке конкурса)."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    try:
        pricelists.remove(base, str(data.get("file") or ""), (access.current_user() or {}).get("login", ""))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True}


@app.get("/api/clients/{client_id}/prices/summary")
async def api_prices_summary(client_id: str, folder: str, record: int | None = None):
    """Общая таблица цен по позициям: НМЦ, интернет (проверенные и из выдачи — «не проверено»), поставщики (прайсы
    и «Отдел закупок»), цены, уже записанные в спецификацию NocoDB (агент, рынки, рыночная цена, доставка), прошлые
    конкурсы с тем же артикулом (своя база цен), лучшая цена. Анализа на сайте нет — позиции из спецификации NocoDB."""
    import asyncio
    client = get_client(client_id)
    base = folder_path(client, folder)
    spec, noco_error = await price_summary.read_spec(client, folder, record)
    hist, hist_info = await asyncio.to_thread(price_summary.history_index, client)
    data = await asyncio.to_thread(price_summary.build, base, spec, hist)
    return {**data, "noco_error": noco_error, "noco_read": bool(spec), "history": hist_info}


# ---------- подготовка заявки (0.15.0, app/bid) ----------
# Пользователь 05.11.2026: «кнопка подготовка документов должна быть на сайте далее идет полная подготовка, с минимум
# вопросов». Одна кнопка — весь пакет; от пользователя — только цена (по желанию) и недостающие сведения.

BID_FILE_DIRS = ("AIExtract/Заявка/", "AIExtract/Поставщикам")


def _bid_view(report: dict | None, base: Path) -> dict | None:
    """Отчёт подготовки заявки для страницы — без правок модели и служебных подробностей."""
    if not report:
        return None
    from .bid import forms as bid_forms
    from .bid.run import BID_DIR
    plan = report.get("plan") or {}
    files = []
    root = base / BID_DIR
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            if p.is_file() and not p.name.startswith("~$"):
                rel = p.relative_to(base).as_posix()
                files.append({"path": rel, "name": p.relative_to(root).as_posix(), "size": p.stat().st_size,
                              "marks": bid_forms.count_marks(p) if p.suffix.lower() == ".docx" else 0})
    keys = ("structure", "documents", "checks", "errors", "gaps", "summary", "participant", "price", "price_values",
            "supplier_files", "noco", "at", "at_text", "model", "usd", "seconds", "backup", "reapplied", "positions_source",
            "skipped_docs")
    view = {k: report.get(k) for k in keys}
    view["requirements"] = plan.get("requirements") or []
    view["notes"] = plan.get("notes") or []
    view["forms"] = [{k: f.get(k) for k in ("doc_n", "title", "source", "file", "marks", "error", "problems")}
                     for f in (report.get("forms") or []) + (report.get("inventory_forms") or [])]
    view["files"] = files
    view["usage_totals"] = (report.get("usage") or {}).get("totals") if isinstance(report.get("usage"), dict) else None
    return view


@app.get("/api/clients/{client_id}/bid")
def api_bid(client_id: str, folder: str):
    """Подготовленная заявка (AIExtract/bid.json, папка AIExtract/Заявка), задача подготовки, участники на выбор."""
    from .bid.run import BID_MODEL, BID_MODELS, load_report
    client = get_client(client_id)
    base = folder_path(client, folder)
    result = load_result(base)
    _fp, docs_with_text = _docs_fingerprint(client.id, folder)
    report = load_report(base)
    latest = db.latest_job(client.id, folder, ("bid",))
    job = job_view(latest)
    if job:
        job["reapply"] = bool(db.job_params(latest).get("reapply"))     # пересчёт цены — без модели
    return {
        "report": _bid_view(report, base),
        "job": job,
        "noco_job": job_view(db.latest_job(client.id, folder, ("noco_bid",))),
        "entities": [{"id": e.id, "name": e.name, "inn": e.inn, "materials": bool(e.materials)}
                     for e in client.legal_entities],
        "entity": (report or {}).get("entity") or (client.legal_entities[0].id if client.legal_entities else None),
        "docs_with_text": docs_with_text,
        "has_analysis": bool(result),
        "positions": len((result or {}).get("positions") or []),
        "analysis_pending": _analysis_pending(client.id, folder),
        "stale": bool(report and result and float(result.get("analyzed_at") or 0) > float(report.get("at") or 0)),
        "models": BID_MODELS if access.is_admin() else [],
        "default_model": BID_MODEL,
    }


@app.post("/api/clients/{client_id}/bid/run")
def api_bid_run(client_id: str, folder: str, entity: str | None = None, model: str | None = None):
    """Подготовить документы заявки: модель читает документацию и сведения участника, сайт собирает пакет."""
    client = get_client(client_id)
    folder_path(client, folder)
    running = db.active_job(client.id, folder, "bid")
    if running:
        return {"job_id": running["id"], "already": True}
    if _analysis_pending(client.id, folder) or db.active_job(client.id, folder, "prepare"):
        raise HTTPException(409, "документы конкурса ещё обрабатываются (идёт подготовка или анализ) — "
                                 "запустите подготовку заявки после этого")
    _fp, docs_with_text = _docs_fingerprint(client.id, folder)
    if not docs_with_text:
        raise HTTPException(400, "нет документов с извлечённым текстом — сначала загрузите и обработайте документацию")
    if entity and not client.entity(entity):
        raise HTTPException(400, "такого участника у клиента нет")
    params = {"entity": entity} if entity else {}
    from .bid.run import BID_MODELS
    if model in BID_MODELS and access.is_admin():      # сотрудник модель не выбирает — настройка сайта
        params["model"] = model
    return {"job_id": db.enqueue(client.id, folder, "bid", params)}


@app.post("/api/clients/{client_id}/bid/price")
def api_bid_price(client_id: str, folder: str, body: dict = Body(...)):
    """Цена заявки: {"mode": "percent", "value": 5} — снижение от НМЦ, %; {"mode": "total", "value": 1000000,
    "vat": "with"|"without"} — общая сумма; {"mode": "none"} — убрать. Формы пересчитываются без модели."""
    from .bid.run import load_report, set_price
    client = get_client(client_id)
    base = folder_path(client, folder)
    report = load_report(base)
    if not report or not report.get("documents"):
        raise HTTPException(400, "документы заявки ещё не готовились — нажмите «Подготовить документы заявки»")
    if db.active_job(client.id, folder, "bid"):
        raise HTTPException(409, "идёт подготовка заявки — цену можно задать после неё")
    mode = str(body.get("mode") or "")
    if mode == "none":
        price = None
    elif mode in ("percent", "total"):
        try:
            value = float(str(body.get("value")).replace(" ", "").replace(",", "."))
        except (TypeError, ValueError):
            raise HTTPException(400, "цена: нужно число")
        if mode == "percent" and not (0 <= value < 100):
            raise HTTPException(400, "снижение — от 0 до 100 %")
        if mode == "total" and value <= 0:
            raise HTTPException(400, "сумма должна быть больше нуля")
        price = {"mode": mode, "value": value}
        if mode == "total":
            price["vat"] = "without" if body.get("vat") == "without" else "with"
    else:
        raise HTTPException(400, "неизвестный способ задать цену")
    set_price(base, price)
    return {"job_id": db.enqueue(client.id, folder, "bid", {"reapply": True})}


@app.post("/api/clients/{client_id}/bid/noco")
def api_bid_noco(client_id: str, folder: str):
    """Записать перечень документов и формы заявки в NocoDB — только по этой кнопке."""
    from .bid.run import load_report
    client = get_client(client_id)
    base = folder_path(client, folder)
    if not (load_report(base) or {}).get("documents"):
        raise HTTPException(400, "документы заявки ещё не готовились")
    running = db.active_job(client.id, folder, "noco_bid")
    if running:
        return {"job_id": running["id"], "already": True}
    return {"job_id": db.enqueue(client.id, folder, "noco_bid")}


@app.get("/api/clients/{client_id}/bid/file")
def api_bid_file(client_id: str, folder: str, path: str):
    """Файл пакета заявки или файл поставщику (скачать)."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    if not path.startswith(BID_FILE_DIRS):
        raise HTTPException(404, "файл не найден")
    target = inside(base, path)
    if not target.is_file():
        raise HTTPException(404, "файл не найден")
    return FileResponse(target, filename=target.name)


@app.get("/api/clients/{client_id}/bid/zip")
def api_bid_zip(client_id: str, folder: str):
    """Весь пакет заявки одним архивом (папки частей сохраняются)."""
    import io
    import zipfile
    from urllib.parse import quote
    from .bid.run import BID_DIR
    client = get_client(client_id)
    base = folder_path(client, folder)
    root = base / BID_DIR
    if not root.is_dir():
        raise HTTPException(404, "пакета заявки ещё нет")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(root.rglob("*")):
            if p.is_file() and not p.name.startswith("~$"):
                z.write(p, p.relative_to(root).as_posix())
    from .tenders import norm_number
    name = f"Заявка {norm_number(folder) or folder}.zip"
    return StreamingResponse(iter([buf.getvalue()]), media_type="application/zip",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


# ---------- чат по документации ----------
# Личный чат (0.20.0): сотрудник видит только свои вопросы и ответы; модель получает только его историю.

def _chat_owner() -> tuple[str, bool]:
    """(логин вошедшего, видит ли он сообщения без автора — до 0.20.0: администратор сайта; вход выключен — все)."""
    user = access.current_user()
    if not user:
        return "", True
    return user["login"], user["role"] == "admin"


@app.get("/api/clients/{client_id}/chat")
def api_chat_history(client_id: str, folder: str):
    """История чата конкурса этого сотрудника и настройки (модели на выбор)."""
    client = get_client(client_id)
    folder_path(client, folder)
    owner, unowned = _chat_owner()
    return {"messages": db.chat_history(client.id, folder, owner=owner, with_unowned=unowned), "personal": bool(owner),
            "models": chat.CHAT_MODELS, "default_model": chat.CHAT_MODEL, "cache_ttl": chat.CHAT_CACHE_TTL}


@app.get("/api/clients/{client_id}/chat/status")
def api_chat_status(client_id: str, folder: str, model: str | None = None, entity: str = ""):
    """Готов ли чат и сколько стоит следующий вопрос: документы в кэше модели (до какого времени) или нет."""
    client = get_client(client_id)
    folder_path(client, folder)
    return chat.cache_status(client.id, folder, model if access.is_admin() else None, _entity(client, entity))


@app.post("/api/clients/{client_id}/chat")
def api_chat_ask(client_id: str, folder: str, data: dict = Body(...), entity: str = ""):
    """Вопрос по документации. Ответ идёт по мере готовности: строки JSON ({"t":"text"…}, в конце {"t":"done"…})."""
    client = get_client(client_id)
    base = folder_path(client, folder)
    model = data.get("model") if access.is_admin() else None   # сотрудник модель чата не выбирает
    owner, unowned = _chat_owner()
    gen = chat.ask(client.id, folder, base, str(data.get("question", "")), model, _entity(client, entity),
                   owner=owner, with_unowned=unowned)
    return StreamingResponse(gen, media_type="application/x-ndjson", headers={"Cache-Control": "no-cache"})


@app.post("/api/clients/{client_id}/chat/clear")
def api_chat_clear(client_id: str, folder: str):
    client = get_client(client_id)
    folder_path(client, folder)
    owner, unowned = _chat_owner()
    return {"deleted": db.chat_clear(client.id, folder, owner=owner, with_unowned=unowned)}

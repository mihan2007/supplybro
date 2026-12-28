"""
ПланФикс: проект конкурса и его задачи для вкладки «Отчёты» (0.53.0, только чтение) и создание задачи-заказа (0.55.0).

Проект конкурса называется «К896 АО «Гринатом» …», в нём лежат задачи-заказы (шаблон «# заказ») и рекламации.
Ключ — файл secrets/API_key_PlanFix.txt (REST API ПланФикса, «Bearer»); пустой файл — отчёт просит вписать ключ,
остальной сайт работает как обычно. Отчёты только читают: /project/list и /task/list (это POST, но чтение: условия
отбора передаются в теле запроса).

Запись — одна: `create_order`, по кнопке «Создать задачу» у заказа поставщику (app/orders.py): файл счёта, задача по
шаблону «# заказ» в проекте конкурса и комментарий с таблицей товара. Описание задачи не передаём: в шаблоне там
заготовка с таблицами оплаты, своё описание её затёрло бы. Ключу нужны права на запись задач, комментариев и файлов;
с ключом «только чтение» ПланФикс откажет, отчёты продолжат работать.

Нумерация К… у клиентов сайта своя (у ИП Саргсян тоже есть К1), а в ПланФиксе — только конкурсы компании. Поэтому
ПланФикс включён лишь для клиентов из PLANFIX_CLIENTS (по умолчанию main), иначе К1 одного клиента открыл бы чужой К1.
"""

from __future__ import annotations

import os
import re
import time
from datetime import datetime
from pathlib import Path

import httpx

URL = os.environ.get("PLANFIX_URL", "https://russiasupply.planfix.ru/rest").rstrip("/")
KEY_PATH = Path(os.environ.get("PLANFIX_KEY_FILE_IN_CONTAINER", "/run/secrets/planfix"))
CLIENTS = {c.strip() for c in os.environ.get("PLANFIX_CLIENTS", "main").split(",") if c.strip()}
TTL = 120                    # секунд: повторное открытие вкладки не опрашивает ПланФикс заново
PAGE = 50
MAX_TASKS = 500

# Поля проекта
P_SIGNED, P_NUMBER, P_SIGN_STATUS, P_DEADLINE, P_LOGISTICS, P_SUPPLY = 27702, 27704, 27696, 27698, 27720, 27692
# Поля задачи
T_ARRIVAL = 27232            # «Планируемая дата комплектации заказа»
PROJECT_FIELDS = ",".join(["id", "name", "link", *map(str, (P_SIGNED, P_NUMBER, P_SIGN_STATUS, P_DEADLINE,
                                                            P_LOGISTICS, P_SUPPLY))])
TASK_FIELDS = f"id,name,link,template,status,dateTime,startDateTime,endDateTime,actualCompletionDate,assignees,{T_ARRIVAL}"

_cache: dict[str, tuple[float, dict]] = {}


class PlanfixError(Exception):
    """Понятный текст для страницы."""


def key() -> str:
    try:
        return KEY_PATH.read_text(encoding="utf-8").strip() if KEY_PATH.is_file() else ""
    except OSError:
        return ""


def enabled(client_id: str) -> bool:
    return client_id in CLIENTS


# ---------- задача-заказ (0.55.0) ----------
ORDER_TEMPLATE = 212         # «# заказ»
F_TYPE, F_SUM, F_INN, F_INVOICE = 26630, 27412, 27736, 26596
# Обязательные поля шаблона, которые знает только закупщик: пустое — заполнить потом в самой задаче.
ORDER_CHOICES = [
    {"id": 27152, "name": "Наше юр. лицо", "values": ["Уточняется", 'ООО "Простор", ИНН 7820074066',
     'ООО "Простор", ИНН 7842219678', "ИП Строк А.В., ИНН 650110731107"]},
    {"id": 26636, "name": "Способ доставки", "required": True, "values": [
        "СДЭК", "Деловые линии", "ПЭК", "Энергия", "ТК Байкал", "ТК ЖелДорЭкспедиция", "DPD", "Почта России",
        "DHL + Почта РФ", "Самовывоз", "Доставка до двери", "Другой пункт выдачи(Прочие)"]},
    {"id": 27186, "name": "Отгрузка", "required": True,
     "values": ["К нам на склад", "Напрямую заказчику", "На уточнении", "В офис!"]},
    {"id": 26652, "name": "Доверенность на получение", "required": True,
     "values": ["Требуется", "Не требуется", "Готова : разовая", "Готова : на период"]},
    {"id": 27526, "name": "Транспортировать без коробки", "required": True, "values": ["Нельзя", "Можно", "Неприменимо"]},
    {"id": 27514, "name": "Получение скидки", "required": True,
     "values": ["Скидка получена", "Не дали скидку", "Неприменимо"]},
    {"id": 27516, "name": "Схема оплаты", "required": True, "values": ["Схема согласована", "Отказали", "Неприменимо"]},
    {"id": 27124, "name": "Срок комплектации заказа, дней", "required": True, "number": True},
]


def order_fields(values: dict) -> list[dict]:
    """Ответы закупщика → customFieldData; значение не из списка — ошибка, пустые пропускаются."""
    out = []
    for f in ORDER_CHOICES:
        v = str(values.get(str(f["id"])) or "").strip()
        if not v:
            continue
        if f.get("number"):
            if not re.fullmatch(r"\d{1,3}", v):
                raise PlanfixError(f"«{f['name']}» — целое число")
            v = int(v)
        elif v not in f["values"]:
            raise PlanfixError(f"«{f['name']}»: нет такого варианта")
        out.append({"field": {"id": f["id"]}, "value": v})
    return out


def _http() -> httpx.AsyncClient:
    token = key()
    if not token:
        raise PlanfixError("не вписан ключ ПланФикса: файл secrets/API_key_PlanFix.txt пуст")
    return httpx.AsyncClient(timeout=60, headers={"Authorization": f"Bearer {token}"})


async def users() -> list[dict]:
    """Сотрудники — для выбора постановщика: [{id: «user:41», name}]."""
    async with _http() as http:
        found = (await _post(http, "/user/list", {"offset": 0, "pageSize": 100, "fields": "id,name,midname,lastname"})
                 ).get("users") or []
    out = []
    for u in found:
        uid = str(u.get("id") or "")
        name = " ".join(x for x in (u.get("name"), u.get("lastname")) if x)
        if uid and name:
            out.append({"id": uid if ":" in uid else f"user:{uid}", "name": name})
    return sorted(out, key=lambda x: x["name"])


_projects: dict[int, str] = {}                     # {номер проекта: название} — названия меняются редко


async def order_tasks(days: int, active: list[int]) -> list[dict]:
    """Задачи-заказы для базы счетов (0.56.0): созданные за days дней и все незавершённые. Только чтение."""
    def num(v):
        try:
            return round(float(str(v).replace("\u00a0", "").replace(" ", "").replace(",", ".")), 2) or None
        except (TypeError, ValueError):
            return None
    fields = "id,name,status,project,counterparty,dateTime,27498,27412,27748"
    raw: dict[int, dict] = {}
    async with _http() as http:
        for flt in ({"type": 12, "operator": "equal", "value": {"dateType": "last", "dateValue": days}},
                    {"type": 10, "operator": "equal", "value": active}):
            got = 0
            while True:
                page = (await _post(http, "/task/list", {
                    "offset": got, "pageSize": 100, "fields": fields, "resultOrder": [{"field": "id", "direction": "desc"}],
                    "filters": [{"type": 51, "operator": "equal", "value": ORDER_TEMPLATE}, flt]})).get("tasks") or []
                got += len(page)
                raw.update({t["id"]: t for t in page})
                if len(page) < 100:
                    break
                if got >= 5000:
                    raise PlanfixError("заказов больше 5000 — список был бы неполным")
        if any((t.get("project") or {}).get("id") and t["project"]["id"] not in _projects for t in raw.values()):
            got = 0
            while True:
                page = (await _post(http, "/project/list", {"offset": got, "pageSize": 100, "fields": "id,name"})
                        ).get("projects") or []
                got += len(page)
                _projects.update({p["id"]: str(p.get("name") or "") for p in page})
                if len(page) < 100 or got >= 10000:
                    break
    out = []
    for t in raw.values():
        f = {x["field"]["id"]: x.get("value") for x in t.get("customFieldData") or []}
        pid = (t.get("project") or {}).get("id")
        at = (t.get("dateTime") or {}).get("dateTimeUtcSeconds") or ""
        try:
            at = datetime.strptime(at, "%Y-%m-%dT%H:%M:%S%z").timestamp()
        except ValueError:
            at = time.time()
        out.append({"id": t["id"], "name": str(t.get("name") or ""), "at": at, "supplier": (t.get("counterparty") or {}).get("name") or "",
                    "project": _projects.get(pid) or (f"проект {pid}" if pid else "без конкурса"),
                    "status_id": (t.get("status") or {}).get("id"), "status": (t.get("status") or {}).get("name") or "",
                    "number": str(f.get(27498) or ""), "amount": num(f.get(27412)), "paid": num(f.get(27748))})
    return out


async def create_order(internal: str, *, name: str, table: str, amount: float, inn: str, fields: list[dict],
                       assigner: str, invoice: tuple[str, bytes] | None, idem: str) -> dict:
    """Создать задачу «# заказ» в проекте конкурса. Возвращает {id, warnings}. idem — постоянный ключ заказа: повтор
    после обрыва связи не создаст вторую задачу."""
    data = await load(internal, fresh=True)
    if not data:
        raise PlanfixError(f"в ПланФиксе нет проекта {internal} — он появляется, когда конкурс выигран")
    warnings = []
    custom = [{"field": {"id": F_TYPE}, "value": "Оплата по счёту"},
              {"field": {"id": F_SUM}, "value": amount}, *fields]
    if inn:
        custom.append({"field": {"id": F_INN}, "value": int(inn)})
    async with _http() as http:
        if invoice:
            try:
                up = await _post(http, "/file/", None, files={"file": invoice}, idem=idem + "-file")
                custom.append({"field": {"id": F_INVOICE}, "value": [int(up["id"])]})
            except (PlanfixError, KeyError, TypeError, ValueError) as exc:
                warnings.append(f"счёт не приложен ({exc}) — приложите его в задаче")
        body = {"name": name, "template": {"id": ORDER_TEMPLATE}, "project": {"id": data["project"]["id"]},
                "customFieldData": custom}
        if assigner:
            body["assigner"] = {"id": assigner}
        made = await _post(http, "/task/", body, idem=idem)
        if not made.get("id"):
            raise PlanfixError("ПланФикс не вернул номер задачи — проверьте в проекте, не создалась ли она")
        try:
            await _post(http, f"/task/{int(made['id'])}/comments/", {"description": table}, idem=idem + "-table")
        except PlanfixError as exc:
            warnings.append(f"таблица товара не добавлена ({exc}) — вставьте её кнопкой «Скопировать таблицу»")
    _cache.pop(internal, None)                     # «Отчёты» сразу увидят новую задачу
    return {"id": int(made["id"]), "warnings": warnings}


async def _post(http: httpx.AsyncClient, path: str, body: dict | None, files: dict | None = None, idem: str = "") -> dict:
    head = {"Idempotency-Key": idem} if idem else {}
    try:
        r = await (http.post(URL + path, files=files, headers=head) if files else
                   http.post(URL + path, json=body, headers=head))
    except httpx.HTTPError as exc:
        raise PlanfixError(f"нет связи с ПланФиксом ({type(exc).__name__})") from exc
    if r.status_code in (401, 403):
        raise PlanfixError("ПланФикс не принял ключ: проверьте файл secrets/API_key_PlanFix.txt и права ключа "
                           "(отчётам нужно чтение проектов и задач, созданию задачи — ещё и запись "
                           "задач, комментариев и файлов)")
    if r.status_code == 429:
        raise PlanfixError("ПланФикс просит подождать: слишком много запросов, повторите через минуту")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400 or data.get("result") == "fail":
        raise PlanfixError(f"ПланФикс ответил ошибкой {r.status_code}: {str(data.get('error') or '')[:200]}")
    return data


def pick_project(projects: list[dict], internal: str) -> dict | None:
    """Проект именно этого конкурса: отбор ПланФикса — «название содержит», поэтому К89 нашёл бы и К896."""
    rx = re.compile(rf"^\W*[КK]\s*-?\s*{re.escape(internal.lstrip('КKкk- '))}(?!\d)", re.I)
    found = [p for p in projects if rx.search(str(p.get("name") or ""))]
    if len(found) > 1:
        raise PlanfixError(f"в ПланФиксе несколько проектов {internal}: " + ", ".join(str(p["id"]) for p in found[:5]))
    return found[0] if found else None


async def load(internal: str, fresh: bool = False) -> dict | None:
    """{project, tasks, loaded_at} или None — проекта с таким номером нет."""
    hit = _cache.get(internal)
    if hit and not fresh and time.time() - hit[0] < TTL:
        return hit[1]
    token = key()
    if not token:
        raise PlanfixError("не вписан ключ ПланФикса: файл secrets/API_key_PlanFix.txt пуст")
    async with httpx.AsyncClient(timeout=40, headers={"Authorization": f"Bearer {token}"}) as http:
        found = await _post(http, "/project/list", {
            "offset": 0, "pageSize": 100, "fields": PROJECT_FIELDS,
            "filters": [{"type": 5001, "operator": "equal", "value": internal}]})
        project = pick_project(found.get("projects") or [], internal)
        if not project:
            return None
        tasks: list[dict] = []
        while True:
            page = (await _post(http, "/task/list", {
                "offset": len(tasks), "pageSize": PAGE, "fields": TASK_FIELDS,
                "filters": [{"type": 5, "operator": "equal", "value": project["id"]}]})).get("tasks") or []
            tasks += page
            if len(page) < PAGE:
                break
            if len(tasks) >= MAX_TASKS:
                raise PlanfixError(f"в проекте больше {MAX_TASKS} задач — отчёт был бы неполным")
    out = {"project": project, "tasks": tasks, "loaded_at": time.time()}
    _cache[internal] = (time.time(), out)
    return out

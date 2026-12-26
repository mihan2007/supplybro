"""
ПланФикс — только чтение (0.53.0): проект конкурса и его задачи для вкладки «Отчёты».

Проект конкурса называется «К896 АО «Гринатом» …», в нём лежат задачи-заказы (шаблон «# заказ») и рекламации.
Ключ — файл secrets/API_key_PlanFix.txt (REST API ПланФикса, «Bearer»); пустой файл — отчёт просит вписать ключ,
остальной сайт работает как обычно. Сайт ничего в ПланФикс не пишет: используются только адреса /project/list
и /task/list (это POST, но чтение: условия отбора передаются в теле запроса).

Нумерация К… у клиентов сайта своя (у ИП Саргсян тоже есть К1), а в ПланФиксе — только конкурсы компании. Поэтому
ПланФикс включён лишь для клиентов из PLANFIX_CLIENTS (по умолчанию main), иначе К1 одного клиента открыл бы чужой К1.
"""

from __future__ import annotations

import os
import re
import time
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


async def _post(http: httpx.AsyncClient, path: str, body: dict) -> dict:
    try:
        r = await http.post(URL + path, json=body)
    except httpx.HTTPError as exc:
        raise PlanfixError(f"нет связи с ПланФиксом ({type(exc).__name__})") from exc
    if r.status_code in (401, 403):
        raise PlanfixError("ПланФикс не принял ключ: проверьте файл secrets/API_key_PlanFix.txt и права ключа "
                           "(нужно чтение проектов и задач)")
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

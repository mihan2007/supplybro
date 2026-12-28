# SupplyBro — сайт для работы с конкурсами

Инструкция для Claude. Версия 0.45.5, 28.11.2026. Здесь — только то, что нужно в каждой сессии; подробности по
частям проекта — в `docs/` (таблица ниже). Читать файл из `docs/` перед работой с этой частью, а не весь `docs/` сразу.

## Общение

- Отвечать по-русски.
- Пользователь — тендерный специалист, не программист: объяснять простыми словами, команды для Ubuntu
  давать готовыми к копированию и по одной (несколько команд в одном блоке он вставляет целиком — бывают ошибки).
- Ключи API в чат не просить и не выводить: только файлами в `secrets/`.

## Что это за проект

Перенос функционала проекта «Тендер Заполняй» (`C:\ClaudeProject\StrokTenderDataExtractor\StrokTenderDataExtractor`:
агент в приложении Claude по `CLAUDE.md`, скрипты `tools\*.py` — NocoDB, архивы, XML, формы, СДЭК, проверка цен)
в локальный сайт. **Проект `StrokTenderDataExtractor` существует отдельно и не меняется** — из него только читать
и копировать нужное в SupplyBro. План — страница Notion «Агент SupplyBro», этап 1: сайт на localhost — загрузка документов, разбор
и запись в NocoDB, чат по документам, выбор конкурса, клиенты и юр. лица, полный автомат без вопросов, защита от инъекций.
Потом — доступ сотрудникам (VPN) и, возможно, сервер.

## Окружение — коротко (подробно — `docs/server.md`, `docs/dropbox.md`)

- Ноутбук: Windows 11, WSL2 Ubuntu-24.04 (пользователь `user_1`), Docker из репозитория Ubuntu. Зарубежные сайты,
  NocoDB и новые библиотеки — только через прокси Windows `127.0.0.1:10809`; пакеты Ubuntu — `mirror.yandex.ru`.
- Запуск: «Запустить SupplyBro.bat» / «Остановить SupplyBro.bat»; вручную — `bash run.sh`. Сайт — http://127.0.0.1:8000.
- Сервер: Kamatera, `/opt/supplybro`, Caddy с HTTPS, https://www.supplybro.ru, вход обязателен. На сервер — только
  закоммиченное и запушенное, «Сервер - отправить версию.bat»; состояние — «Сервер - состояние.bat».
- Папки конкурсов — Dropbox `Агент\<клиент>\<К-номер …>\`, результаты — `AIExtract\`; на сервере — rclone.
- Данные сайта — `DATA_DIR`, ключи — `secrets/` (в git и образ не попадают). GitHub `mihan2007/supplybro` — пушит пользователь.

## Карта проекта

| Часть | Код | Описание |
|---|---|---|
| Адреса сайта и API | `app/main.py`, `app/config.py` | — |
| Страница конкурса, вкладки | `app/static/index.html`, `app.js`, `app.css`, `app/tender_list.py` | `docs/interface.md` |
| Вход, роли, админ-панель | `app/access.py`, `auth.py`, `admin.py`, `login.py`, `static/admin.*`, `static/login.*`, `static/start.html` | `docs/access.md` |
| Документы и папки конкурсов | `app/docs/`, `app/tenders.py`, `app/tender_rename.py` | `docs/documents.md` |
| Анализ ИИ, изменения | `app/analysis/` | `docs/analysis.md` |
| Промты клиентов | `app/prompt_store.py` | `docs/prompts.md` |
| Чат | `app/chat.py` | `docs/chat.md` |
| Вход для агента Тима (Telegram) | `app/bot_api.py` | `docs/bot.md` |
| Поиск цен, «Все цены» | `app/prices/`, `app/price_summary.py` | `docs/prices.md` |
| Прайсы, предложения, поставщики | `app/pricelists.py`, `offers.py`, `supplier_brands.py`, `supplier_base.py` | `docs/purchase.md` |
| Почта поставщикам | `app/mail.py`, `mail_inbox.py`, `mail_templates.py`, `supplier_requests.py`, `supplier_threads.py` | `docs/mail.md` |
| Заказы поставщикам, задача-заказ в ПланФиксе | `app/orders.py`, `app/planfix.py` (`create_order`) | `docs/orders.md` |
| База счетов | `app/invoices.py`, `app/planfix.py` (`order_tasks`), `static/invoices.*` | `docs/invoices.md` |
| Подготовка заявки | `app/bid/` | `docs/bid.md` |
| Отчёты: карта исполнения контракта | `app/contract_map.py`, `app/planfix.py` | `docs/reports.md` |
| Обработчик задач, база сайта | `app/worker.py`, `db.py`, `jobctl.py` | `docs/jobs.md` |
| NocoDB | `app/nocodb.py`, `noco_tables.py`, `noco_bases.py`, `spec_delete.py`, `app/analysis/noco_write.py`, `tools/nocodb_client.py` | `docs/nocodb.md` |
| Клиенты, ключи, скрипты старого проекта | `config/clients.json`, `secrets/`, `tools/` | `docs/config.md` |
| Сервер, запуск, Dropbox | `run.sh`, `compose*.yml`, `server/`, `dropbox/`, `*.bat` | `docs/server.md`, `docs/dropbox.md` |

Ещё: `DECISIONS.md` — решения пользователя с датами (новые — дописывать туда); `PLAN.md` — план по этапам;
`CHANGELOG.md` — что менялось в каждой версии; `docs/history.md` — устаревшие описания;
`docs/archive/CLAUDE.full-0.45.4.md` — прежний полный `CLAUDE.md` (только для справки).

## Главные запреты

- Структуру NocoDB (таблицы, колонки) менять только с согласия пользователя; чужие записи и спецификации агента
  не перезаписывать (подробно — `docs/nocodb.md`).
- Проект `StrokTenderDataExtractor` не менять — только читать и копировать нужное.

## Как Claude работает с проектом

- Подключить к сессии папки `C:\ClaudeProject\supplybro` и `C:\Users\User 1\Dropbox\Агент` (для клиента «Тест»
  хватит `…\Агент\ServerTest`); старый проект —
  только если нужно что-то из него прочитать или скопировать, ничего в нём не менять.
- Доступа к WSL пользователя у Claude нет: команды для Ubuntu выполняет пользователь.
- Проверять код: в облачной песочнице (Python, Playwright, скриншоты страницы с подставными данными) и в Linux-VM
  устройства (`device_bash`: есть сеть до app.nocodb.com и доступ к `secrets/`). Удаление файлов в подключённой папке
  по умолчанию запрещено; git в VM — только читающие команды с `--no-optional-locks`.
- На каждое изменение: `VERSION` + запись в `CHANGELOG.md`. Библиотеки — точные версии не моложе двух недель.
- `.bat` — UTF-8 без BOM, переводы строк CRLF, `chcp 65001` во второй строке, метки латиницей; остальные файлы — LF.

## Как вести описание

- Новая часть или заметное изменение — в соответствующий файл `docs/` (или новый, и строку в карту выше).
  В `CLAUDE.md` — только то, что нужно в каждой сессии. Устаревшее — переносить в `docs/history.md`.
- Решения пользователя — в `DECISIONS.md`.

## Открытые вопросы к пользователю

- Эталоны: какие 3–5 конкурсов, подтверждены ли их данные в NocoDB.
- Создать ли в «Реестре конкурсов» колонку «Участник» (выбор из списка) и заполнить: К933 — ООО «Простор»,
  остальные К922–К939 — ИП Строк, старые — пусто. Без прямого «да» NocoDB не трогать.
- Тестовая копия NocoDB так и не решена: 27.10.2026 пользователь попросил сразу «анализ и добавление в базу данных»;
  защита — запрет менять чужие записи без подтверждения (см. «NocoDB»).
- Доступ сотрудникам с других компьютеров — решено 08.11.2026: сервер Kamatera + Caddy с HTTPS (вход — 0.16.0).
  Открыто: как на сервер попадёт база сайта (`DATA_DIR`), резервные копии. Папки конкурсов — rclone с
  Dropbox (0.23.0); на сервере: подключить, дождаться «Up to date», сверить с копией `/opt/supplybro-tenders`,
  переключить `TENDERS_DIR`.
- Ключ Claude (`sk-ant-usr-…`) работает с API (проверено 27.10.2026: модели claude-sonnet-5-5, claude-opus-5-5,
  claude-haiku-5-5). Ключ был вставлен в чат — рекомендовано выпустить новый и заменить файл. Ключа OpenAI нет.

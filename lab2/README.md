# Fuel Route Planner · ЛР2

Учебный микросервисный backend: водитель едет из Ясс, получает достижимые АЗС по маршруту с учётом запаса хода, типа топлива, лимита объезда и часов работы, выбирает одну и, если пропустил её, получает новый план от текущей позиции. Повтор события о пропуске не создаёт второго пересчёта.

Все факты ниже привязаны к коду ветки `docs/9-demo`, выросшей из `main` 731c9b6 (B1–B7 приняты). Демо-прогоны раздела 8 выполнены из чистой копии; ревизия каждого прогона записана в его JSON и в [tests/demo/snapshot/README.md](tests/demo/snapshot/README.md). Этот файл — результат B8 ([#9](https://github.com/yr3kdvdv/fuel-route-planner/issues/9)); оценку он не прогнозирует, тег не ставится до приёмки.

Связанные документы: [бриф](docs/brief.md) · [backlog](docs/backlog.md) · [архитектура](docs/architecture.md) · [ADR 0001 хранение](docs/adr/0001-storage.md) · [ADR 0002 пересчёт](docs/adr/0002-recalculation.md) · [контракты](contracts/README.md) · [REST](contracts/rest.md) · [репетиция защиты](docs/defense.md) · [граф OSRM](docs/routing-graph.md).

## 1. Описание

| Что видит водитель | Кто отвечает |
|---|---|
| Выбирает машину из справочника или вводит бак и расход, видит запас хода «≈286 км» | vehicle |
| Видит АЗС на карте, в радиусе, вдоль маршрута | catalog (данные загружает import из OpenStreetMap) |
| Получает маршрут, время до АЗС и «+4 мин» объезда | routing (OSRM или фиксированный граф) |
| Получает список подходящих АЗС с объяснением, почему каждая предложена или исключена | planner |
| Едет, отправляет GPS-точки; после пропуска видит «Идёт пересчёт», затем «Выберите АЗС» | trip → RabbitMQ → planner → RabbitMQ → trip |

Вне шестёрки (по уточнению преподавателя): компонент доступа `auth` (JWT), шлюз nginx, PostgreSQL, RabbitMQ, OSRM. RAG не используется: подбор — геозапросы и правила расчёта.

## 2. Архитектура

```mermaid
flowchart LR
  C["Клиент"] -->|"/v1/* на 127.0.0.1:8080 (make up), 8090 (make demo), 8091 (make demo-osrm)"| GW["Шлюз nginx<br/>auth_request, X-Request-ID"]
  GW --> AUTH["auth (JWT)"]
  GW --> IMP["import :8001"] & CAT["catalog :8002"] & VEH["vehicle :8004"] & PL["planner :8005"] & TR["trip :8006"]
  IMP -->|"batch API"| CAT
  PL -->|"/v1/range"| VEH
  PL -->|"/internal/v1/routes, /detours"| RT["routing :8003"]
  PL -->|"/internal/v1/stations/corridor"| CAT
  TR -->|"GET /internal/v1/plans/{id}"| PL
  TR -->|"StopMissed.v1 (outbox)"| MQ[("RabbitMQ frp.events")]
  MQ --> PL
  PL -->|"PlanReady.v1 (outbox)"| MQ
  MQ --> TR
  RT --> OSRM["OSRM или фиксированный граф"]
  IMP --- DBI[("import_db")]
  CAT --- DBC[("catalog_db + PostGIS")]
  VEH --- DBV[("vehicle_db")]
  PL --- DBP[("planner_db")]
  TR --- DBT[("trip_db")]
```

Подробно — [architecture.md](docs/architecture.md) (схема владения, трасса REST, путь после пропуска, статусы, отказы).

**Выбор технологий и причины** (решения B0, проверенные в B1–B7):

| Решение | Почему | Цена |
|---|---|---|
| Python 3.12 + FastAPI | один стек на шесть сервисов, OpenAPI из кода сверяется с контрактом (`make contracts`, K4) | производительность не цель ЛР2 |
| REST внутри и снаружи | простая трасса, `X-Request-ID` через шлюз и сервисы | синхронная цепочка planner → vehicle, routing, catalog ограничена бюджетом 8 с |
| RabbitMQ для пропуска остановки | пересчёт не теряется при отказе planner; повтор доставки защищён ключом и inbox ([ADR 0002](docs/adr/0002-recalculation.md)) | повторы, задержка, outbox/inbox и сторож в двух сервисах |
| Один PostgreSQL 17, отдельная БД и роль на сервис, PostGIS только в catalog | изоляция данных доказуема (smoke B1–B3: чужая роль не подключается), экономия памяти на Mac ([ADR 0001](docs/adr/0001-storage.md)) | общий сервер — общая точка отказа (`make faults` F2) |
| OSRM, граф вне Git | реальные дороги без публичного сервера; фиксированный граф для тестов и `make demo` | граф готовится вручную (≈1.45 ГиБ пика на полосу Яссы–Бухарест) |
| nginx как шлюз | один внешний порт, проверка токена до сервиса, закрыты `/internal/*` | правила маршрутов в конфиге шлюза |

## 3. Установка (Mac mini M4, arm64)

Нужны Docker Desktop (Compose v2) и Python 3.9+ на хосте (только стандартная библиотека — для `smoke` и `demo`). Если `docker` нет в PATH, Makefile сам берёт `/Applications/Docker.app/Contents/Resources/bin/docker`.

```sh
make doctor   # архитектура, Docker, лимиты, arm64-образы; ничего не устанавливает
make env      # lab2/.env из lab2/.env.example со случайными секретами (mode 600, в Git не попадает)
```

`lab2/.env` из версий до B8 содержит `AUTH_SERVICE_CLIENTS` вместо `PLANNER_CLIENT_SECRET`/`TRIP_CLIENT_SECRET`: compose остановится с «run make env». Удалите старый файл и повторите `make env`. Тома `frp_*`, созданные со старыми паролями, с новым файлом не откроются: `make clean` удаляет их **вместе с данными** (профили, каталог, поездки). В новой копии репозитория без старых томов `make clean` не нужен.

## 4. Конфигурация (без секретов)

Вся настройка — переменные окружения. Секреты — только в `lab2/.env`; каждый контейнер получает лишь свой пароль БД и свой секрет клиента.

| Переменная `lab2/.env` | Назначение |
|---|---|
| `POSTGRES_PASSWORD`, `IMPORT_/CATALOG_/VEHICLE_/PLANNER_/TRIP_DB_PASSWORD` | суперпользователь (только initdb) и роль каждой БД |
| `RABBITMQ_USER`, `RABBITMQ_PASSWORD` | брокер (vhost `frp`) |
| `AUTH_TEST_USERS`, `AUTH_ADMIN_USERS` | учебные учётные записи `driver_a`, `driver_b`, `ops_admin` (роль admin запускает импорт) |
| `PLANNER_CLIENT_SECRET`, `TRIP_CLIENT_SECRET`, `IMPORT_CLIENT_SECRET` | сервисные клиенты; compose собирает из них список для auth |
| `GATEWAY_PORT` (8080), `RABBITMQ_UI_PORT` (15672), `LOG_LEVEL` | порты на 127.0.0.1 для `make up` и уровень логов. `make demo` и `make demo-osrm` подставляют свои: 8090/15673 и 8091/15674 |

Переменные каждого сервиса (адреса соседей, таймауты, лимиты) — в его README: [import](services/import/README.md), [catalog](services/catalog/README.md), [routing](services/routing/README.md), [vehicle](services/vehicle/README.md), [planner](services/planner/README.md), [trip](services/trip/README.md).

## 5. Запуск

### Весь стек

```sh
make up       # postgres, rabbitmq, auth, шесть сервисов, шлюз; ждёт healthy
make smoke    # 100 проверок через настоящий шлюз
make down     # остановить, тома сохранить;  make clean — с удалением томов
```

### Шесть отдельных команд запуска

Каждый сервис поднимается своей командой только со своими зависимостями (своя БД и её миграция, auth для JWKS, брокер — у planner и trip). Проверено 19.12.2026 на свежем проекте `frp9i`:

```sh
C="docker compose -f lab2/compose.yaml --env-file lab2/.env -p frp"
$C up -d --wait import    # → auth import postgres            /ready {"database":"up"}
$C up -d --wait catalog   # → auth catalog postgres           /ready {"database":"up"}
$C up -d --wait routing   # → auth routing (без БД)           /ready {"fixture":"up"}
$C up -d --wait vehicle   # → auth postgres vehicle           /ready {"database":"up"}
$C up -d --wait planner   # → auth planner postgres rabbitmq  /ready {"database":"up","broker":"up"}
$C up -d --wait trip      # → auth postgres rabbitmq trip     /ready {"database":"up","broker":"up"}
$C exec planner python -c "import urllib.request as u;print(u.urlopen('http://127.0.0.1:8005/ready').read())"
```

В zsh строку команды держите в массиве (`C=(docker compose …)`, затем `"${C[@]}" up …`): zsh не делит переменную на слова.

### Порты, данные, доступ

| Сервис | Порт (только внутренняя сеть) | Свои данные | Внешний API через шлюз (токен пользователя) |
|---|---|---|---|
| import | 8001 | `import_db` / `import_svc` | `POST /v1/imports`, `GET /v1/imports/{id}` — роль admin |
| catalog | 8002 | `catalog_db` + PostGIS / `catalog_svc` | `GET /v1/stations` (bbox, радиус, топливо, сеть), `GET /v1/stations/{id}` |
| routing | 8003 | нет, граф в движке | нет; только planner: `/internal/v1/routes`, `/internal/v1/detours` |
| vehicle | 8004 | `vehicle_db` / `vehicle_svc` | `GET /v1/vehicle-models`, `POST/GET/PATCH /v1/vehicles`, `POST /v1/range` |
| planner | 8005 | `planner_db` / `planner_svc` | `POST /v1/plans`, `GET /v1/plans/{id}` |
| trip | 8006 | `trip_db` / `trip_svc` | `POST /v1/trips`, `PUT /v1/trips/{id}/selected-stop`, `POST …/positions`, `POST …/replan`, `GET /v1/trips/{id}` |

На хост опубликованы только шлюз и консоль RabbitMQ, обе на 127.0.0.1: для `make up` — 8080 и 15672, для `make demo` — 8090 и 15673, для `make demo-osrm` — 8091 и 15674 (smoke I5, CT13, IM9). Роль сервиса не подключается к чужой БД (smoke B1–B3). Чужие таблицы никто не читает: соседи доступны только по API. Владелец ресурса — `sub` из токена; чужая поездка, план или профиль дают тот же 404, что несуществующие: тела ответов совпадают, кроме `request_id` и `instance` (`instance` — запрошенный путь, он у двух запросов разный) (smoke D5–D6, demo A2–A3).

## 6. API и примеры

Контракты — источник истины: [contracts/openapi/](contracts/openapi/) (по файлу на сервис), события [StopMissed.v1 и PlanReady.v1](contracts/events/), сводка [rest.md](contracts/rest.md). Swagger UI каждого сервиса — `/docs` внутри сети compose (наружу шлюз публикует только `/v1/*`); `make contracts` проверяет, что OpenAPI кода совпадает с контрактом.

Пример из прогона `make demo` (учебная дорога, синтетические данные; порт демо-стека 8090):

```sh
TOKEN=$(curl -s -X POST 127.0.0.1:8090/v1/auth/token -H 'Content-Type: application/json' \
  -d '{"username":"driver_a","password":"<из lab2/.env>"}' | python3 -c 'import json,sys;print(json.load(sys.stdin)["access_token"])')
curl -s -X POST 127.0.0.1:8090/v1/plans -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{
  "origin": {"lat": 47.1585, "lon": 27.6014}, "destination": {"lat": 43.765, "lon": 25.898624},
  "departure_at": "2026-12-15T08:00:00+02:00",
  "vehicle": {"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": 7},
  "fuel": {"fuel_l": 25}, "reserve_l": 5, "max_detour_min": 10}'
```

Ответ (сокращён, факт прогона): `status: stop_required`, 7 кандидатов, первый `st-node-170` с `display` `{"distance": "170.0 км", "fuel_at_arrival": "≈13.1 л", "detour": "+4 мин", "arrival_local": "10:09", "hours": "круглосуточно"}`; `st-node-2858` исключена: «при прибытии останется 4.994 л, это меньше резерва 5 л (точное сравнение до округления); на экране ≈5.0 л и запас ≈286 км».

**Пример для водителя** после пропуска (G4): «Выберите АЗС»: Учебная АЗС 200a — 28.5 км, +4 мин, останется ≈11.0 л, приезд 10:59, открыто до 22:00. Достижима: до станции 28.5 км по дорогам, … объезд 4 мин из 10, … после полной заправки до финиша хватит.

## 7. Тестирование

| Команда | Что проверяет | Где запускается |
|---|---|---|
| `python3 tools/check.py` | комплект и шесть числовых примеров, без приложения | хост |
| `make unit`, `make test` | платформа (53) и сервисы на живых процессах: catalog 109, import 47, vehicle 130, routing 43, planner 107, trip 59 | свои контейнеры, tmpfs-БД |
| `make contracts` | схемы, примеры, OpenAPI кода всех сервисов = контракт (K4) | контейнер |
| `make e2e` | пропуск через RabbitMQ между отдельными контейнерами: повтор StopMissed, падение planner после COMMIT до ACK, поздний PlanReady | стенд `frp-e2e-*` |
| `make faults` | routing, БД, брокер останавливаются по одному; таймауты, `/ready`, восстановление, доступ, request_id, нет утечек | стенд `frp-faults-*` |
| `make smoke` | шлюз, доступ, изоляция БД, отказ и пауза PostgreSQL, отказ auth, логи | стек `make up` |
| `make demo` | история защиты на фиксированных данных (раздел 8) | проект `frpdemo`, порт 8090 |
| `make demo-osrm` | реальный маршрут на локальном OSRM и реальных АЗС | проект `frposrm`, порт 8091 |
| `make routing-osrm` | routing против настоящего OSRM (граф уезда) | свой стенд |

CI (`.github/workflows/lab2-platform.yml`, linux/amd64) на main 731c9b6 — [run 50513287470](https://github.com/yr3kdvdv/fuel-route-planner/actions/runs/50513287470): unit 53, catalog 109, import 47, vehicle 130, routing 43, planner 107, trip 59, `contracts: OK`, faults «all experiments passed», smoke 100/100; комплект — [run 50513287436](https://github.com/yr3kdvdv/fuel-route-planner/actions/runs/50513287436). В B8 в тот же workflow добавлен шаг `make demo`; на amd64 он ещё не запускался (ветка не опубликована).

## 8. Результаты экспериментов

Ограничение для всех опытов: один Mac mini M4 (arm64, 10 CPU, Docker Desktop 29.10.2, 10.7 ГиБ для Docker). Идентификаторы поездок и планов в JSON обезличены.

### Демо на фиксированных данных — `make demo`

Вход: учебная дорога 400 км из Ясс по азимуту 200° (не реальные дороги, 0.045 с/м) и 14 учебных АЗС `lab2/tests/planner/data/` (синтетические). **Числа ниже — свойства этой дороги, не реального маршрута.** Результат: `lab2/tests/demo/out/demo-run.json` и схема `out/demo.html`. Факты таблицы — прогон из чистой копии (ревизия — в snapshot/README.md), снимок — [`tests/demo/snapshot/`](tests/demo/snapshot/) (JSON и HTML).

| Шаг | Вход | Ожидание | Факт |
|---|---|---|---|
| S0 | `compose ps`, `/ready` в каждом контейнере | 6 × healthy, 200 | 6 × running/healthy, 200; planner и trip `{"broker":"up","database":"up"}`, routing `{"fixture":"up"}` |
| C1 | 14 АЗС через batch API, токен svc:import | 200, 14 | 200 created 14 |
| A1 | без токена | 401 | 401 `token_missing` |
| V1–V3 | профиль 50 л / 7 л, `/v1/range` резерв 5 | 642 857.14 и 285 714.29 м; 285.7 км → 5.001 л, 285.8 км → 4.994 л | совпало, 285.8 км `reachable: false` |
| P1 | 50 л (полный бак), лимит 10 | `reachable_without_stop` | 22 л на финише, 9 АЗС для просмотра |
| P2 | 25 л, лимит 10 | `stop_required`, несколько АЗС | 7 АЗС, первая st-node-170: 170.0 км, +4 мин, ≈13.1 л, 10:09 |
| P3 | 25 л, лимит 10 → 13 | st-node-120 (150 м от трассы, объезд 780 с) исключена, затем кандидат | 10: `detour_exceeds_limit` 780 с; 13: rank 8 из 8, +13 мин |
| P4, P5 | граница резерва, топливо, часы | 2857 да / 2858 нет; 100 mismatch; 150, 210 closed; 230, 240 hours_unknown | совпало |
| A2, A3 | чужой и несуществующий план токеном B; чужая поездка токеном B и несуществующая токеном A | по два 404, тела равны без `request_id` и `instance` | 404 `plan_not_found` ×2 и 404 `trip_not_found` ×2, тела равны |
| T1 | поездка с st-node-170 | 201 active v1 | 201 «В пути» |
| G1 | P1 (до съезда), P1' (85 м точность), P2 | accepted 0 / noise 0 / accepted 1 | совпало |
| G2, G3 | P3; повтор P3 с тем же seq | 202 replanning v2; тот же 202 `duplicate` | совпало |
| G4 | опрос `GET /v1/trips/{id}` | awaiting_selection v2, новые АЗС | ≈0.3 с, 7 АЗС от текущей позиции |
| L1 | логи по request_id P3 | шлюз → trip → planner → trip | 9 строк: `stop_missed`, `event_published StopMissed.v1`, `replan_started`, `plan_created`, `replan_stored`, `event_published PlanReady.v1`, `plan_ready_applied` |
| E0 | отрицательный контроль: тот же StopMissed v2 на ключ без очереди | `routed=false`, обработки нет | `routed=false`; `duplicate_stop_missed` 0→0, состояние прежнее |
| E1a | контроль: тот же StopMissed v2 в `frp.events`, planner на паузе | доставлено, но не обработано — это ещё не успех | `routed=true`; `duplicate_stop_missed` 0→0 |
| E1 | planner снят с паузы | обработка именно этого event_id и одно применение | planner `duplicate_stop_missed` 0→1 по этому event_id и повторная отправка того же PlanReady; trip `duplicate_plan_ready` 0→1; `plan_requests` [v2 ready attempt 1], 1 PlanReady, `plan_applications` [v2], ответ API прежний |
| H1 | `compose down` и `up` без `-v` | профиль, каталог, поездка те же | совпало, перезапуск 8.4 с |
| F1–F4 | routing остановлен | 502 с request_id, без адресов; поиск и поездка работают; лог; восстановление | 502 `routing_error` меньше чем за 0.1 с; 200 и 200; строки шлюза и planner; после старта routing план 200 |

Итог: 27 PASS, 0 FAIL (время — в snapshot/README.md; образы собраны заранее). Планы на учебной дороге — 0.05–0.12 с.

### Реальный маршрут — `make demo-osrm`

Подготовка (один раз, с сетью): выгрузка Geofabrik Румынии от 18.12.2026 и граф OSRM полосы Яссы–Бухарест, оба вне Git — [routing-graph.md](docs/routing-graph.md#граф-яссыбухарест-для-make-demo-osrm-b8-9-факт-19122026). Во время прогона сеть не нужна: import читает файл с сервера внутри сети compose, routing спрашивает локальный `osrm-routed`.

| Шаг | Вход | Ожидание (свойство) | Факт |
|---|---|---|---|
| R0 | `/ready` шести сервисов | routing `osrm: up` | 6 × 200 |
| R1 | `POST /v1/imports {region: romania, source: geofabrik}` | succeeded | 43.7 с: seen 3028, created 2071, invalid 957, fuel_inferred 1426, delivered 2071 |
| R2 | Яссы (47.1585, 27.6014) → Бухарест, Piața Unirii (44.4268, 26.1025) | длиннее 285.7 и короче 642.9 км | 437.2 км, 324 мин, 4924 точки линии |
| R3 | бензин 50 л, 7 л/100 км, резерв 5 | `reachable_without_stop` | да, 68 АЗС для просмотра, план за 1.5 с (бюджет 8 с) |
| R4 | 25 л, лимит 10 мин | `stop_required`, есть кандидаты | 35 кандидатов; исключены: топливо 11, объезд 12, ниже резерва 34; полнота complete; первая OMV — 6.2 км, +0 мин, ≈24.6 л, график неизвестен |
| R5 | лимит 10 → 13 мин | 13 ⊇ 10, добавлены объезды 600–780 с | 35 → 41, добавлены 6 АЗС с объездом 612–736 с |
| R6 | OSRM остановлен | 502, routing `/ready` 503, поиск 200 | 502 `routing_error` за 0.01 с; `/ready` 503 `{"osrm":"down"}`; поиск в 5 км от Ясс 200 (22 АЗС) |
| R7 | OSRM запущен | `/ready` 200 без перезапуска routing | 200 |

Итог: 8 PASS, 0 FAIL, весь `make demo-osrm` из чистой копии — 61.8 с. Память после прогона: osrm-routed 251.5 МиБ, routing 119.7 МиБ, import 69.9 МиБ. R7 проверяет готовность routing после возврата OSRM; новый план после R7 не запрашивается.

**Что реально удалось на Mac:** подготовить граф (extract 9.4 с, пик 1.45 ГиБ), поднять весь стек с OSRM, импортировать все АЗС Румынии, построить планы и показать отказ движка. **Не делалось на реальном маршруте:** поездка с GPS-точками и пересчёт (они показаны только на учебной дороге), сверка выбора АЗС с картой глазами, `make routing-osrm` на графе полосы. Первая АЗС при 25 л — в 6 км от старта: planner сортирует по объезду, затем по расстоянию, а не по «последней возможной» остановке; это правило B5, а не ошибка.

### Воспроизведение из чистой копии

Новый прогон делайте на **текущей ревизии PR** (её SHA — в тексте PR и в передаче), а не на ревизии исторического снимка:

1. Один раз **с сетью**: `make doctor`, затем `make demo` — скачиваются базовые образы (postgres, rabbitmq, nginx, python, OSRM) и пакеты `apt`/`pip` из Dockerfile, образы собираются. Без этого шага `up --build` без сети не пройдёт. Для `make demo-osrm` с сетью же готовятся выгрузка и граф ([routing-graph.md](docs/routing-graph.md)).
2. Дальше без внешней сети: `git clone` в пустой каталог → `git checkout <SHA PR>` (без `lab2/.env`) → `make demo` (сам вызывает `make env`) → `make demo-down` → `make demo-osrm`.

Снимок в [tests/demo/snapshot/](tests/demo/snapshot/) — результат одного такого прогона; его ревизия и отличия от среды автора записаны в [snapshot/README.md](tests/demo/snapshot/README.md). Холодная установка на втором компьютере с пустым кешем Docker не проверялась.

Чистая копия нашла дефект, которого не было видно в рабочей: на `b372f66` файл `lab2/tests/demo/compose.osrm.yaml` не попал в Git (корневой `.gitignore` игнорирует `*.osrm*`), и `make demo-osrm` падал. Исправлено переименованием в `compose-osrm.yaml` (`152ca56`).

## 9. Соответствие восьми критериям методички

Вес — из [backlog](docs/backlog.md#что-показать-по-критериям-readme_pad). Оценка не прогнозируется.

| Вес | Критерий | Команда или ссылка | Наблюдение (факт) | Пробелы |
|---:|---|---|---|---|
| 20% | Сервисы | §5 «Шесть отдельных команд», `make demo` S0 | шесть контейнеров, порты 8001–8006, свой `/ready`, разные бизнес-операции | все сервисы на одном стеке Python/FastAPI; горизонтальное масштабирование не проверялось (ЛР3) |
| 20% | Архитектура | [architecture.md](docs/architecture.md), [ADR 0001](docs/adr/0001-storage.md), [ADR 0002](docs/adr/0002-recalculation.md), smoke B1–B3 | своя БД и роль у каждого; роль не подключается к чужой БД; соседи только по API | один сервер PostgreSQL — общая точка отказа (осознанный компромисс ADR 0001) |
| 15% | Взаимодействие | demo L1, G2–G4, E0–E1; `make e2e` | REST-цепочка planner → vehicle/routing/catalog; StopMissed → planner → PlanReady → trip за ≈0.3 с; повторная доставка обработана (лог planner и trip по event_id) и дала одно применение; контроли недоставки и необработанной доставки не засчитываются | нагрузочные повторы и долгая недоступность брокера на демо-стенде не показаны (есть в `make faults`) |
| 10% | Хранение | demo H1, smoke CT12/CT16, `make e2e` fault 1 | после `compose down`/`up` профиль, АЗС и поездка v2 те же | резервное копирование и миграции «назад» не входят в ЛР2 |
| 10% | API и документация | `contracts/openapi/*.json`, `make contracts` (K4), §6 | OpenAPI кода = контракт для всех шести; примеры из прогона | Swagger UI только внутри сети compose; наружу не опубликован |
| 5% | Доступ | demo A1–A3, smoke D1–D6, S1–S4, I6–I8 | владелец 200; без токена 401; второй пользователь 404, неотличимый от несуществующего | учебные учётные записи из `.env`, регистрации нет (вне шестёрки по уточнению) |
| 10% | Логи и ошибки | demo L1, F1, F3; smoke L1–L4; `make faults` | JSON-логи с timestamp, service, level, request_id, message; поиск цепочки по request_id; 502/503/504 без stack trace и адресов; таймауты в бюджете 8 с | централизованного сбора логов нет: `docker compose logs` |
| 10% | Тесты | §7, CI run 50513287470 | unit и сервисные тесты, контракты, e2e, faults, smoke на amd64; граничные случаи (резерв 5.001/4.994, часы, топливо) | шаг `make demo` в CI ещё не прогонялся на amd64; реальный OSRM в CI не запускается (граф вне Git) |

## 10. Выводы и ограничения

- Шесть сервисов запускаются и проверяются по отдельности и вместе; демонстрация не зависит от сети аудитории и публичного OSRM.
- Асинхронный путь после пропуска даёт один актуальный план даже при повторной доставке события; цена — outbox, inbox, ключи и сторож в двух сервисах.
- **Компромисс:** один сервер PostgreSQL с отдельными БД и ролями вместо пяти серверов: изоляция данных доказуема ролями и проверена smoke, по оценке ADR 0001 памяти нужно меньше (сравнительного замера пяти серверов не было), но остановка сервера затрагивает пять сервисов сразу (`make faults` F2).
- Ограничения MVP: один регион, одна выбранная остановка, нет пробок и цен, расход — паспортная оценка, неизвестный график показывается явно. Числа учебной дороги не переносятся на реальный маршрут.
- Дальше (ЛР3): Kubernetes, параллельный расчёт объездов, несколько остановок.

# Архитектура Fuel Route Planner (ЛР2)

Статус: предложение для согласования (B0, Issue #1). Все числа, координаты и идентификаторы ниже — **учебные данные**, а не результаты прогонов. Реализация и проверки по API и БД — в B1–B7.

Связанные документы: [ADR 0001 · хранение](adr/0001-storage.md), [ADR 0002 · пересчёт](adr/0002-recalculation.md), [общие правила контрактов](../contracts/README.md), [REST](../contracts/rest.md), [схемы событий](../contracts/events/), [примеры](../contracts/examples/).

## 1. Компоненты и владение данными

Шесть бизнес-сервисов — отдельные процессы со своими API, конфигурацией, логами, `/health` и `/ready`. Доступ, клиент, шлюз, прокси, PostgreSQL, RabbitMQ и OSRM в шестёрку не входят. RAG исключён: подбор АЗС — геозапросы и правила расчёта.

```mermaid
flowchart LR
  subgraph EXT["Вне шестёрки"]
    UI["UI / клиент<br/>опрашивает GET /v1/trips/{id}"]
    RP["Reverse proxy<br/>TLS, единственный внешний порт"]
    GW["Шлюз API<br/>маршрутизация /v1/*, X-Request-ID,<br/>закрывает /internal/*"]
    AUTH["Доступ<br/>выдача и проверка токена (JWT, sub)"]
    OSRM["OSRM<br/>дорожный граф региона"]
    MQ[("RabbitMQ<br/>frp.events, publisher confirms,<br/>retry и DLQ")]
    subgraph PG["PostgreSQL: один сервер, отдельные БД и роли"]
      DBI[("import_db / import_svc")]
      DBC[("catalog_db + PostGIS / catalog_svc")]
      DBV[("vehicle_db / vehicle_svc")]
      DBP[("planner_db / planner_svc")]
      DBT[("trip_db / trip_svc")]
    end
  end

  subgraph SIX["Шесть бизнес-сервисов"]
    IMP["import<br/>загрузка выгрузки OSM, нормализация<br/>POST /v1/imports, GET /v1/imports/{id}<br/>данные: задания, регион, checksum"]
    CAT["catalog<br/>геопоиск АЗС<br/>GET /v1/stations, POST /internal/v1/stations/corridor<br/>данные: станции, топливо, сеть, часы, GiST-индекс"]
    ROU["routing<br/>дороги и объезды<br/>POST /v1/routes, POST /v1/detours<br/>данные: своей постоянной БД нет"]
    VEH["vehicle<br/>профиль и запас хода<br/>GET /v1/vehicle-models, POST /v1/vehicles, POST /v1/range<br/>данные: модификации, профили владельцев"]
    PLN["planner<br/>отбор и сортировка АЗС<br/>POST /v1/plans, GET /v1/plans/{id}<br/>данные: результаты расчётов, ключи пересчёта, outbox"]
    TRP["trip<br/>сопровождение поездки<br/>POST /v1/trips, PUT …/selected-stop, POST …/positions, POST …/replan, GET /v1/trips/{id}<br/>данные: поездка, точка, выбор, route_version, inbox, outbox"]
  end

  UI --> RP --> GW
  GW -. проверка токена .-> AUTH
  GW --> CAT & VEH & PLN & TRP & IMP
  IMP -- "POST /internal/v1/stations/batch" --> CAT
  PLN -- "REST: путь, объезды" --> ROU
  PLN -- "REST + X-On-Behalf-Of: запас хода, профиль" --> VEH
  PLN -- "REST: коридор" --> CAT
  TRP -- "REST + X-On-Behalf-Of: план для поездки" --> PLN
  ROU -- HTTP --> OSRM
  TRP -- "relay: StopMissed.v1" --> MQ
  MQ -- StopMissed.v1 --> PLN
  PLN -- "relay: PlanReady.v1" --> MQ
  MQ -- PlanReady.v1 --> TRP
  IMP --- DBI
  CAT --- DBC
  VEH --- DBV
  PLN --- DBP
  TRP --- DBT
```

| Процесс | Операция | API (внешнее через шлюз / внутреннее) | Собственные данные |
|---|---|---|---|
| import | Загружает выгрузку `amenity=fuel`, нормализует, передаёт изменения каталогу. Повтор не создаёт дублей | `POST /v1/imports`, `GET /v1/imports/{id}` (внешние, роль admin) | `import_db`: задания, регион, версия и checksum источника, ключ `(osm_type, osm_id)` |
| catalog | bbox, радиус, коридор вдоль маршрута, фильтр по топливу и сети | `GET /v1/stations`, `GET /v1/stations/{id}` (внешние); `POST /internal/v1/stations/corridor`, `POST /internal/v1/stations/batch` (внутренние) | `catalog_db` + PostGIS: станции, координаты, топливо, сеть, `opening_hours`, IANA-зона |
| routing | Базовый путь, расстояние и время до АЗС, длительность пути через АЗС, объезд | `POST /v1/routes`, `POST /v1/detours` (внутренние) | Нет постоянной БД. Граф хранит OSRM снаружи |
| vehicle | Справочник, профиль владельца, литры из процентов, запас хода, остаток при прибытии | `GET /v1/vehicle-models`, `POST/GET/PATCH /v1/vehicles…` (внешние); `POST /v1/range` (внешний и внутренний) | `vehicle_db`: модификации, профили (owner = `sub`) |
| planner | Собирает данные, фильтрует, сортирует, объясняет; потребитель StopMissed.v1 | `POST /v1/plans`, `GET /v1/plans/{id}` (внешние); `GET /internal/v1/plans/{id}` | `planner_db`: планы, `plan_requests` с UNIQUE `(trip_id, route_version, event_type)`, где `event_type='StopMissed'`, outbox с UNIQUE `event_id` |
| trip | Поездка, выбранная АЗС, последняя точка, правила пропуска и отклонения, `route_version`; потребитель PlanReady.v1 | `POST /v1/trips`, `PUT /v1/trips/{id}/selected-stop`, `POST /v1/trips/{id}/positions`, `POST /v1/trips/{id}/replan`, `GET /v1/trips/{id}` | `trip_db`: поездки, точки, смещения станций применённого плана, `plan_applications` с UNIQUE `(trip_id, route_version)`, inbox `event_id`, outbox |

**Как новый план возвращается водителю.** Planner не обращается к клиенту. Результат пересчёта приходит в trip событием PlanReady.v1. Trip сохраняет его в поездке, а клиент каждые 2 с (учебное значение) опрашивает `GET /v1/trips/{id}`. Сначала он видит `replanning` («Идёт пересчёт»), затем одно из трёх: `awaiting_selection` с вариантами, `no_suitable_stations` («Подходящих АЗС нет» и причина) или `replan_failed` («Не удалось рассчитать маршрут»).

**Владелец во внутренних вызовах.** Внешний запрос несёт пользовательский JWT, `sub` — владелец. Сервис → сервис ходит с сервисным токеном и заголовком `X-On-Behalf-Of: <sub>`. Получатель доверяет заголовку только при валидном сервисном токене. Шлюз удаляет `X-On-Behalf-Of` из внешних запросов. В асинхронном пути planner берёт `sub` из `owner_sub` события StopMissed.v1. Подробно — [contracts/README.md, раздел 5](../contracts/README.md#5-доступ-и-владелец).

## 2. Обычный запрос (REST)

```mermaid
sequenceDiagram
  autonumber
  participant C as Клиент
  participant G as Шлюз
  participant P as planner
  participant R as routing
  participant V as vehicle
  participant K as catalog
  C->>G: POST /v1/plans (Bearer, X-Request-ID: 0c6e…02)
  G->>G: проверка токена, sub = владелец, удалить X-On-Behalf-Of
  G->>P: POST /v1/plans (X-Request-ID тот же)
  P->>R: POST /v1/routes (старт, финиш), таймаут 3 с
  R-->>P: 400 000 м, 18 000 с, геометрия
  par параллельно, таймаут 2 с каждому
    P->>V: POST /v1/range (25 л, резерв 5 л, 7 л/100 км), X-On-Behalf-Of
    V-->>P: range_m = 285 714.2857…
  and
    P->>K: POST /internal/v1/stations/corridor (геометрия, buffer 2 000 м)
    K-->>P: 8 станций
  end
  P->>P: отсев по топливу (кандидат с дизелем st-100)
  par одна волна, не более 4 параллельных вызовов, таймаут 3 с каждому
    P->>R: POST /v1/detours, пакет 1 (st-120, st-150)
  and
    P->>R: пакет 2 (st-170, st-200)
  and
    P->>R: пакет 3 (st-240, st-260)
  and
    P->>R: пакет 4 (st-2858)
  end
  R-->>P: distance_to_station_m, duration_via_station_s, detour_s
  P->>P: запас ≥ резерв, график на прибытие, объезд ≤ лимит, сортировка
  P->>P: сохранить план (planner_db)
  P-->>G: 200 status=stop_required, 4 варианта
  G-->>C: 200
```

**Таймауты (учебные) и бюджет.** routing → OSRM 2.5 с на вызов OSRM (внутри `/v1/detours` вызовы OSRM по станциям пакета идут параллельно). planner → routing 3 с на вызов, planner → vehicle и catalog 2 с. Худший случай: базовый путь 3 с + (vehicle ∥ catalog) 2 с + одна волна объездов 3 с = **8 с**, это общий бюджет planner. Кандидаты после отсева делятся не более чем на 4 пакета, поэтому вторая волна не нужна. `/v1/detours` принимает до 25 станций, при большем числе пакеты растут, а не волны.

**Ответы при сбоях:**
- базовый путь: таймаут → 504 `routing_timeout`, ошибка → 502 `routing_error`; routing вернул `no_route` → **422 `no_route`** «Маршрут между точками не найден». Это отдельно и от «АЗС нет», и от отказа.
- часть объездов не посчитана, но есть **хотя бы один** подходящий вариант → 200, `completeness=partial`, `unchecked_station_ids`. Только в этом случае бывает 200 с `partial`.
- подходящих нет, а часть станций не проверена → 504 `partial_dependency_timeout` (причина — таймаут) или 502 `partial_dependency_failure` (причина — ошибка). `no_suitable_stations` при `partial` не выдаётся никогда.
- чужой `vehicle_id` → vehicle отвечает скрывающим 404, planner — 404 `vehicle_not_found` ([пример](../contracts/examples/plans-post-foreign-vehicle-404.json)).

## 3. Путь после пропуска (очередь)

```mermaid
sequenceDiagram
  autonumber
  participant C as Клиент
  participant T as trip
  participant TDB as trip_db
  participant RT as relay trip
  participant MQ as RabbitMQ
  participant P as planner
  participant PDB as planner_db
  participant RP as relay planner
  C->>T: POST /positions P1, P2 (счётчик пропуска 0 → 1)
  C->>T: POST /positions P3
  T->>T: behind_station_ids = станции плана v1 с offset < along_m 201 300
  T->>TDB: BEGIN, route_version 1→2, status=replanning, INSERT outbox StopMissed.v1, COMMIT
  T-->>C: 202 status=replanning
  RT->>TDB: SELECT outbox … FOR UPDATE SKIP LOCKED
  RT->>MQ: publish persistent, ждать confirm
  MQ-->>RT: ack (publisher confirm)
  RT->>TDB: UPDATE outbox SET published_at
  MQ->>P: deliver StopMissed.v1 (manual ack)
  P->>PDB: tx1 INSERT plan_requests (trip_id, 2, 'StopMissed') ON CONFLICT, attempt+1 только при status=processing
  P->>P: расчёт (routing, vehicle, catalog по REST, X-On-Behalf-Of = owner_sub)
  P->>PDB: tx2 план + plan_requests.status=ready + INSERT outbox PlanReady.v1, COMMIT
  P->>MQ: ACK StopMissed (только после COMMIT)
  RP->>MQ: publish PlanReady.v1, confirm
  MQ->>T: deliver PlanReady.v1
  T->>TDB: BEGIN, INSERT inbox event_id, UPDATE trips … WHERE status='replanning' AND route_version=2, INSERT plan_applications, COMMIT
  T->>MQ: ACK PlanReady
  C->>T: GET /v1/trips/{id}
  T-->>C: 200 status=awaiting_selection, route_version=2, варианты
```

Топология (предложение): exchange `frp.events` (topic, durable); ключи `trip.stop_missed.v1`, `planner.plan_ready.v1`; очереди `planner.stop_missed.v1`, `trip.plan_ready.v1` (durable, сообщения persistent, prefetch 4); у каждой своя `.retry` (TTL, возврат в основную) и `.dlq`.

**Ключ дедупликации** — `(trip_id, route_version, event_type)` с `event_type='StopMissed'`, **без версии**. Ключ описывает бизнес-факт «пересчёт версии N после пропуска», а не формат сообщения. Если в переходный период придут и `StopMissed.v1`, и `StopMissed.v2` об одном пропуске, второе найдёт тот же ключ и пересчёта не будет.

**tx1 у planner (М3).** `INSERT … ON CONFLICT (trip_id, route_version, event_type) DO UPDATE SET attempt = plan_requests.attempt + 1 WHERE plan_requests.status = 'processing' RETURNING …`. Если строка уже в конечном статусе (`ready`, `no_suitable_stations`, `failed`), `attempt` не меняется и расчёта нет. Planner сбрасывает `published_at = NULL` у **сохранённой** строки outbox с тем же `event_id` (UNIQUE `event_id`), relay публикует её повторно, затем ACK.

**Применение у trip (М4).** `UPDATE trips SET status=…, plan_id=…, … WHERE trip_id=$t AND status='replanning' AND route_version=$v` и `INSERT plan_applications` в одной транзакции. 0 обновлённых строк — игнор и лог `stale_plan_ready` или `duplicate_plan_ready`, затем ACK. Сторож делает то же самое: `UPDATE trips SET status='replan_failed' WHERE trip_id=$t AND status='replanning' AND route_version=$v AND pending_since < now() - interval '120 s'`.

**Отображение PlanReady в статус trip.** `ready` → `awaiting_selection`; `no_suitable_stations` → `no_suitable_stations` («Подходящих АЗС нет» + `reason`); `failed` → `replan_failed` («Не удалось рассчитать маршрут»).

**Повторы в planner.**
- Ошибка или таймаут зависимости → attempt не удался, `nack` в `.retry` (TTL 5 с после первой попытки, 30 с после второй). На третьей неудаче planner атомарно пишет `status=failed` и PlanReady `failed`, `attempt=3`, затем ACK.
- `completeness=partial` без подходящих станций считается неудачной попыткой и тоже уходит в retry. После третьей — `failed` с `partial_dependency_timeout` или `partial_dependency_failure`.
- `no_route` — постоянная ошибка: сразу `failed`, без повторов.
- planner_db недоступна (М10): записать попытку нельзя, поэтому `nack` в `.retry` (30 с) **без счёта попыток**, сообщение не теряется. Такой цикл может длиться дольше 120 с, водителя защищает сторож trip (`replan_failed`). Поздний результат после восстановления будет проигнорирован условным UPDATE.
- Худшее время трёх попыток: 3 × 8 с + 5 с + 30 с = 59 с < 120 с сторожа.

## 4. Статусы поездки

| Из | Событие | В | route_version |
|---|---|---|---|
| — | `POST /v1/trips` без станции / со станцией | `awaiting_selection` / `active` | 1 |
| `awaiting_selection`, `active` | `PUT /selected-stop` (станция из текущего плана) | `active` | без изменений |
| `active` | пропуск (раздел 5) | `replanning` | +1 |
| `replanning` | PlanReady `ready` / `no_suitable_stations` / `failed` | `awaiting_selection` / `no_suitable_stations` / `replan_failed` | без изменений |
| `replanning` | сторож 120 с | `replan_failed` | без изменений |
| `replan_failed`, `no_suitable_stations` | `POST /replan` (`trigger=manual_retry`) | `replanning` | +1 |
| `active`, `awaiting_selection` | отклонение (раздел 5) | `off_route` | без изменений |
| `off_route` | `PUT /selected-stop` с новым `plan_id` из `POST /v1/plans` от текущей позиции | `active` | +1, новая геометрия |
| любой, кроме `completed` | финиш (детали вне B0) | `completed` | — |

Во время `replanning` точки сохраняются, но правила пропуска и отклонения не применяются до получения результата.

## 5. Правило пропуска, отклонение и фильтр шума

Trip хранит геометрию маршрута текущей версии и смещения станций применённого плана (`offset_along_route_m`, их вернул catalog через planner). Смещение выбранной АЗС — `station_offset_m`. Для каждой точки вычисляется проекция на маршрут: `along_m` (сколько пройдено вдоль маршрута) и `cross_track_m` (удаление от линии).

Шум (точка не участвует в правилах, но сохраняется для журнала):
- `accuracy_m > 50`;
- `recorded_at` не позже последней принятой точки (повтор или перестановка); повтор того же `seq` возвращает прежний ответ;
- скачок со скоростью > 200 км/ч от предыдущей принятой точки;
- `along_m` меньше предыдущего более чем на 300 м (откат проекции).

**Пропуск остановки.** Подряд K = 2 принятые точки, у каждой `along_m ≥ station_offset_m + 500` и `cross_track_m ≤ 100`, при этом заезда не было (ни одной точки ближе 150 м к АЗС со скоростью < 5 км/ч). Две точки нужны, чтобы одна ошибочная проекция не вызвала пересчёт.

**Станции позади (В1).** В момент пропуска trip сам вычисляет `behind_station_ids` — все станции применённого плана (кандидаты и исключённые) с `offset_along_route_m < along_m` по маршруту **старой** версии — и кладёт их в StopMissed.v1 вместе с `source_plan_id`. Planner исключает станции по id с причиной `behind_position` и смещения старого маршрута сам не сравнивает: у него нет этой геометрии, а trip ей владеет.

**Отклонение от маршрута (В4).** Подряд 2 принятые точки с `cross_track_m > 150`. Trip ставит `status=off_route` и StopMissed **не** публикует: `along_m` вне маршрута не имеет смысла, а пересчёт от старого маршрута был бы неверен. Принятый путь: клиент вызывает синхронный `POST /v1/plans` от текущей позиции до прежнего финиша, затем `PUT /v1/trips/{id}/selected-stop` с `plan_id`, `station_id` и `expected_route_version`. Trip получает план через `GET /internal/v1/plans/{id}` (с `X-On-Behalf-Of`), проверяет владельца, поднимает `route_version` и заменяет геометрию. `trip_id` сохраняется, поэтому клиент продолжает опрашивать ту же поездку. `POST /replan` из `off_route` запрещён (409).

**Остаток топлива в точке** — оценка: `fuel_l_start − along_m / 1000 × l_per_100km / 100`, если водитель не прислал `fuel_l_manual` (тогда берётся ручное значение и отсчёт идёт от этой точки).

## 6. Трасса трёх GPS-точек (учебная)

Вход: поездка из [примера 25 л](../contracts/examples/plans-post-25l.json) (`plan_id=4a5b…6c02`), выбрана `st-200` (`station_offset_m = 200 000`), старт 25 л в 08:00 +02:00, `l_per_100km = 7`, резерв 5 л, `max_detour_min = 10`, финиш на 400 000 м. Значения `along_m` и `cross_track_m` заданы как учебные результаты проекции, а не вычислены из координат.

| Шаг | Вход | Проекция | Решение trip | trip.status / route_version | Идентификаторы |
|---|---|---|---|---|---|
| 0 | `PUT /selected-stop st-200` | — | выбор сохранён | `active` / 1 | `trip_id=3b1f9c2e-8d47-4a6b-b0e1-5c2d7f9a6e13` |
| P1 | 45.7012, 27.1801, acc 12 м, 10:28:00 | along 199 400, cross 20 | до АЗС, счётчик 0 | `active` / 1 | `request_id=6a1b…a001` |
| P1' | 45.6390, 27.2410, acc 85 м, 10:31:00 | — | шум (точность), счётчик не меняется | `active` / 1 | `request_id=6a1b…a002` |
| P2 | 45.6905, 27.1858, acc 15 м, 10:33:00 | along 200 650, cross 30 | прошёл +650 ≥ +500, счётчик 1 | `active` / 1 | `request_id=6a1b…a003` |
| P3 | 45.6850, 27.1890, acc 10 м, 10:36:00 | along 201 300, cross 25 | счётчик 2 → пропуск; `behind_station_ids` = st-100, st-120, st-150, st-170, st-200; одна транзакция: версия 2, `replanning`, outbox StopMissed.v1 | `replanning` / 2 | `request_id=6a1b…a004`, `event_id=7f3c2a10-5b8e-4c1d-9a2f-1e6b0c4d8a01` |
| E1 | relay → RabbitMQ (confirm) → planner | — | `plan_requests (trip, 2, 'StopMissed')` attempt 1, расчёт, план + outbox PlanReady.v1, ACK | `replanning` / 2 | `causation_event_id=7f3c…8a01`, `request_id` тот же |
| E2 | PlanReady.v1 → trip | — | условный UPDATE для версии 2 прошёл, `plan_applications (trip, 2)` | `awaiting_selection` / 2 | `event_id=c2d4e6f8-1a3b-4c5d-8e7f-9a0b1c2d3e04`, `plan_id=9e8d7c6b-…7c61` |
| G | `GET /v1/trips/{id}` | — | клиент видит 2 варианта | `awaiting_selection` / 2 | новый `request_id` клиента |

Снимок в StopMissed.v1: позиция P3, `fuel_l = 10.909` (25 − 201.3 × 0.07, оценка), цель — финиш, оставшийся путь 198 700 м, ограничения `reserve_l=5`, `max_detour_min=10`, `fuel_type=petrol`, `tank_l=50`, `l_per_100km=7`, пропущенная `st-200`, `source_plan_id`, `behind_station_ids`. Полные тела — [event-StopMissed.v1.json](../contracts/examples/event-StopMissed.v1.json), [event-PlanReady.v1.json](../contracts/examples/event-PlanReady.v1.json), [trips-positions-post-p3.json](../contracts/examples/trips-positions-post-p3.json), [trips-get-after-replan.json](../contracts/examples/trips-get-after-replan.json).

Результат от P3 (запас 84 414.29 м): `st-240` через 38 700 м, остаток 8.200 л, график неизвестен; `st-260` через 58 700 м, 6.800 л; `st-2858` через 84 500 м — 4.994 л < 5, исключена. `st-200` попала в коридор нового маршрута (1.3 км позади), но исключена по id с `behind_position`.

Альтернативные исходы той же версии:
- водитель на P3 ввёл вручную 6.4 л: запас 20 000 м, впереди всё дальше → PlanReady `no_suitable_stations`, `all_beyond_range` → trip `no_suitable_stations` ([событие](../contracts/examples/event-PlanReady.v1-no-suitable.json), [поездка](../contracts/examples/trips-get-no-suitable.json));
- три неудачные попытки → PlanReady `failed` ([событие](../contracts/examples/event-PlanReady.v1-failed.json)) → `replan_failed`.

## 7. Отказы и логические дыры (разбор на бумаге, проверка — #7)

Различаем: **повтор вычисления** — planner посчитал тот же `(trip_id, route_version, 'StopMissed')` второй раз после сбоя. Это допустимо, наружу уходит один результат. **Двойное применение плана** — trip дважды изменил поездку для одной версии или применил план старой версии. Это дефект.

| Сценарий | Что происходит | Ожидаемое состояние |
|---|---|---|
| planner упал после COMMIT tx2 до ACK | повторная доставка StopMissed; tx1 видит конечный статус, `attempt` не растёт, сохранённой строке outbox сбрасывается `published_at`, тот же `event_id` уходит снова | одна строка ключа, один план; trip отбрасывает дубль через inbox |
| planner упал во время расчёта (до tx2) | повторная доставка, строка в `processing`, `attempt` 1 → 2, расчёт заново | повтор вычисления, допустимо |
| relay trip опубликовал, но упал до `published_at` | StopMissed уйдёт второй раз с тем же `event_id` | planner: конфликт ключа → сохранённый результат; один план |
| PlanReady пришёл дважды | inbox по `event_id`; при другом `event_id` условный UPDATE обновит 0 строк (статус уже не `replanning`), UNIQUE `plan_applications (trip_id, 2)` — вторая защита | одно применение, второе — лог `duplicate_plan_ready` |
| запоздалый PlanReady для `route_version=1`, когда в trip уже 2 | условный UPDATE: 0 строк | игнор, лог `stale_plan_ready`, ACK |
| routing недоступен при пересчёте | attempt 1 и 2 через `.retry`; на 3-й PlanReady `failed`, `attempt=3` | trip `replan_failed`; клиент видит «Не удалось рассчитать маршрут» и может вызвать `POST /replan` |
| часть объездов не посчитана, подходящих нет | неудачная попытка → retry; после 3 → `failed` `partial_dependency_*` | не выдаётся ложное «АЗС нет» |
| все станции проверены, ни одна не подходит | PlanReady `no_suitable_stations`, `completeness=complete` | trip `no_suitable_stations`, текст «Подходящих АЗС нет» и причина |
| planner_db недоступна | `nack` в `.retry` без счёта попыток | сторож через 120 с → `replan_failed`; поздний результат игнорируется |
| сообщение не проходит схему или неизвестная версия | reject без requeue → `.dlq`, лог с `event_id` | trip остаётся `replanning` до сторожа |
| брокер недоступен долго | outbox копится в trip_db; сторож → `replan_failed` | водитель не ждёт бесконечно |
| пропущенная станция снова предложена | trip передаёт `behind_station_ids`, planner исключает по id | `st-200` в `excluded` с `behind_position` |
| клиент подделал `X-On-Behalf-Of` | шлюз удаляет заголовок; без сервисного токена сервис его игнорирует и берёт `sub` из пользовательского JWT | нельзя действовать от имени другого пользователя |
| чужой `vehicle_id` в `POST /v1/plans` | planner → vehicle с `X-On-Behalf-Of`; vehicle проверяет владельца | 404 `vehicle_not_found`, как для несуществующего |
| чужой `plan_id` в `POST /v1/trips` или `PUT /selected-stop` | trip → planner `GET /internal/v1/plans/{id}` с `X-On-Behalf-Of` | 404 `plan_not_found` |

Как это будет доказано в #7 (B6): по API — после повторной доставки `GET /v1/trips/{id}` возвращает тот же `plan_id` и `route_version`. По БД — `SELECT count(*) FROM plan_requests WHERE trip_id=… AND route_version=2` = 1 в planner_db и `SELECT count(*) FROM plan_applications WHERE trip_id=… AND route_version=2` = 1 в trip_db. В логах trip есть `duplicate_plan_ready` или `stale_plan_ready` с тем же `request_id`. Сейчас это только описание.

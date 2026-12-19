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
    IMP["import<br/>загрузка выгрузки OSM, нормализация<br/>POST /v1/imports, GET /v1/imports/{id}<br/>данные: задания, регион, checksum<br/>отказ: catalog упал → delivery_failed, повтор"]
    CAT["catalog<br/>геопоиск АЗС<br/>GET /v1/stations, POST /internal/v1/stations/corridor<br/>данные: станции, топливо, сеть, часы, GiST-индекс<br/>отказ: БД упала → 503"]
    ROU["routing<br/>дороги и объезды<br/>POST /internal/v1/routes, POST /internal/v1/detours<br/>данные: своей постоянной БД нет<br/>отказ: OSRM упал → 502/504"]
    VEH["vehicle<br/>профиль и запас хода<br/>GET /v1/vehicle-models, POST /v1/vehicles, POST /v1/range<br/>данные: модификации, профили владельцев<br/>отказ: БД упала → 503"]
    PLN["planner<br/>отбор и сортировка АЗС<br/>POST /v1/plans, GET /v1/plans/{id}<br/>данные: результаты расчётов, ключи пересчёта, outbox<br/>отказ: routing упал → 502/504, не «АЗС нет»"]
    TRP["trip<br/>сопровождение поездки<br/>POST /v1/trips, PUT …/selected-stop, POST …/positions, POST …/replan, GET /v1/trips/{id}<br/>данные: поездка, точка, выбор, route_version, геометрия версии, inbox, outbox<br/>отказ: брокер упал → GPS принимается, outbox копится"]
  end

  UI --> RP --> GW
  GW -. проверка токена .-> AUTH
  GW --> CAT & VEH & PLN & TRP & IMP
  IMP -- "POST /internal/v1/stations/batch" --> CAT
  PLN -- "/internal/v1/routes, /internal/v1/detours" --> ROU
  PLN -- "/v1/range + X-On-Behalf-Of" --> VEH
  PLN -- "/internal/v1/stations/corridor" --> CAT
  TRP -- "/internal/v1/plans/{id} + X-On-Behalf-Of" --> PLN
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

| Процесс | Операция | API (внешнее через шлюз / внутреннее) | Собственные данные | Поведение при отказе зависимости |
|---|---|---|---|---|
| import | Загружает выгрузку `amenity=fuel`, нормализует, передаёт изменения каталогу. Повтор не создаёт дублей | `POST /v1/imports`, `GET /v1/imports/{id}` (внешние, роль admin) | `import_db`: задания, регион, версия и checksum источника, ключ `(osm_type, osm_id)` | Вызывает catalog (`/internal/v1/stations/batch`). catalog недоступен → задание `delivery_failed`, повтор поставки идемпотентен по `(osm_type, osm_id)`, import_db цела, `/ready`=200. import_db недоступна → 503, `/ready`=503 |
| catalog | bbox, радиус, коридор вдоль маршрута, фильтр по топливу и сети | `GET /v1/stations`, `GET /v1/stations/{id}` (внешние); `POST /internal/v1/stations/corridor`, `POST /internal/v1/stations/batch` (внутренние) | `catalog_db` + PostGIS: станции, координаты, топливо, сеть, `opening_hours`, IANA-зона | Зависит только от catalog_db. БД недоступна → 503 `database_unavailable` на всех операциях, `/ready`=503. Отказ import на поиск не влияет |
| routing | Базовый путь, расстояние и время до АЗС, длительность пути через АЗС, объезд | `POST /internal/v1/routes`, `POST /internal/v1/detours` (внутренние) | Нет постоянной БД. Граф хранит OSRM снаружи | Вызывает OSRM (2.5 с). OSRM ошибка → 502 `osrm_error`, таймаут → 504 `osrm_timeout`, `/ready`=503 при недоступном OSRM |
| vehicle | Справочник, профиль владельца, литры из процентов, запас хода, остаток при прибытии | `GET /v1/vehicle-models`, `POST/GET/PATCH /v1/vehicles…` (внешние); `POST /v1/range` (внешний и внутренний) | `vehicle_db`: модификации, профили (owner = `sub`) | Зависит только от vehicle_db. БД недоступна → 503, `/ready`=503 |
| planner | Собирает данные, фильтрует, сортирует, объясняет; потребитель StopMissed.v1 | `POST /v1/plans`, `GET /v1/plans/{id}` (внешние); `GET /internal/v1/plans/{id}` | `planner_db`: планы, `plan_requests` с UNIQUE `(trip_id, route_version, event_type)`, где `event_type='StopMissed'`, outbox с UNIQUE `event_id` и UNIQUE `(trip_id, route_version)` (один PlanReady на версию), аренда `lease_until` | Вызывает routing, vehicle, catalog. routing недоступен → 502 `routing_error` / 504 `routing_timeout`, **не** «АЗС нет»; vehicle или catalog — 502/504 с их кодом; planner_db недоступна → 503, `/ready`=503. Брокер недоступен → синхронные планы работают, `/ready`=200 (`checks.broker=down`), PlanReady копится в outbox |
| trip | Поездка, выбранная АЗС, последняя точка, правила пропуска и отклонения, `route_version`; потребитель PlanReady.v1 | `POST /v1/trips`, `PUT /v1/trips/{id}/selected-stop`, `POST /v1/trips/{id}/positions`, `POST /v1/trips/{id}/replan`, `GET /v1/trips/{id}` | `trip_db`: поездки, точки, смещения станций применённого плана, `plan_applications` с UNIQUE `(trip_id, route_version)`, inbox `event_id`, outbox | Вызывает planner (`GET /internal/v1/plans/{id}`). planner недоступен → `POST /v1/trips` и `PUT /selected-stop` с новым планом 502/504; GPS принимается. Брокер недоступен → GPS принимается, StopMissed копится в outbox, `/ready`=200 (`checks.broker=down`), сторож 120 с даёт `replan_failed`. trip_db недоступна → 503, `/ready`=503 |

Полные контракты — [OpenAPI](../contracts/openapi/), сводка — [rest.md](../contracts/rest.md), порты — [contracts/README.md, раздел 9](../contracts/README.md#9-openapi-и-учебные-порты).

**Как новый план возвращается водителю.** Planner не обращается к клиенту. Результат пересчёта приходит в trip событием PlanReady.v1. Trip сохраняет его в поездке, а клиент каждые 2 с (учебное значение) опрашивает `GET /v1/trips/{id}`. Сначала он видит `replanning` («Идёт пересчёт»), затем одно из трёх: `awaiting_selection` с вариантами, `no_suitable_stations` («Подходящих АЗС нет» и причина) или `replan_failed` («Не удалось рассчитать маршрут»).

**Владелец во внутренних вызовах.** Внешний запрос несёт пользовательский JWT, `sub` — владелец. Сервис → сервис ходит с сервисным токеном и заголовком `X-On-Behalf-Of: <sub>`. Получатель доверяет заголовку только при валидном сервисном токене. Шлюз удаляет `X-On-Behalf-Of` из внешних запросов. В асинхронном пути planner берёт `sub` из `owner_sub` события StopMissed.v1. Подробно — [contracts/README.md, раздел 5](../contracts/README.md#5-доступ-и-владелец).

### Почему import и catalog — разные сервисы

- **Разные данные.** import хранит задания, регион, версию и checksum выгрузки. catalog хранит станции с координатами и GiST-индексом PostGIS. Общих таблиц нет.
- **Разный ритм.** Импорт — редкий тяжёлый пакет: разбор `.osm.pbf` занимает минуты CPU и памяти. Поиск — частые короткие чтения на каждом запросе плана и карты.
- **Независимые отказы.** Падение или долгий импорт не мешают поиску: catalog отдаёт последние принятые данные. Отказ catalog переводит задание в `delivery_failed`, а уже разобранные данные остаются в import_db.
- **Идемпотентная поставка.** Повтор пачки по `(osm_type, osm_id)` не создаёт дублей, поэтому `delivery_failed` безопасно повторять.
- **Масштабирование в ЛР3.** catalog масштабируется репликами под чтение, import остаётся одним экземпляром-заданием (Job).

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
  P->>R: POST /internal/v1/routes (старт, финиш), таймаут 3 с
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
    P->>R: POST /internal/v1/detours, пакет 1 (st-120, st-150)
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

**Таймауты (учебные) и бюджет.** routing → OSRM 2.5 с на вызов OSRM (внутри `/internal/v1/detours` вызовы OSRM по станциям пакета идут параллельно). planner → routing 3 с на вызов, planner → vehicle и catalog 2 с. Худший случай: базовый путь 3 с + (vehicle ∥ catalog) 2 с + одна волна объездов 3 с = **8 с**, это общий бюджет planner. Кандидаты после отсева делятся не более чем на 4 пакета, поэтому вторая волна не нужна. `/internal/v1/detours` принимает до 25 станций, при большем числе пакеты растут, а не волны.

**Ответы при сбоях:**
- базовый путь: таймаут → 504 `routing_timeout`, ошибка → 502 `routing_error`; routing вернул `no_route` → **422 `no_route`** «Маршрут между точками не найден». Это отдельно и от «АЗС нет», и от отказа.
- часть объездов не посчитана, но есть **хотя бы один** подходящий вариант → 200, `completeness=partial`, `unchecked_station_ids`. Только в этом случае бывает 200 с `partial`.
- подходящих нет, а часть станций не проверена → 504 `partial_dependency_timeout` (причина — таймаут) или 502 `partial_dependency_failure` (причина — ошибка). `no_suitable_stations` при `partial` не выдаётся никогда.
- чужой `vehicle_id` → vehicle отвечает скрывающим 404, planner — 404 `vehicle_not_found` ([пример](../contracts/examples/plans-post-foreign-vehicle-404.json)).

**Откуда planner берёт параметры машины.**
- **Запрос с `vehicle_id`.** Planner вызывает `POST /v1/range` с `vehicle_id` (сервисный токен `svc:planner` + `X-On-Behalf-Of`). vehicle проверяет владельца и возвращает запас хода и объект `vehicle {vehicle_id, fuel_type, tank_l, consumption_l_per_100km}` ([пример](../contracts/examples/range-post-on-behalf-200.json)).
- **Запрос с явным `vehicle {…}`.** Planner всегда передаёт в `/v1/range` все параметры из своего запроса, включая `fuel_type`. Смешивать `vehicle_id` с параметрами схема запрещает. vehicle возвращает их же с `vehicle_id=null`, поэтому `vehicle.fuel_type` в ответе всегда заполнен.
- **`timezone`** (IANA) planner кладёт в `constraints` плана, trip берёт её оттуда для снимка StopMissed.
- **Как используются.** `fuel_type` — фильтр станций, `tank_l` — проверка «после полного бака хватит до финиша», `consumption_l_per_100km` — остаток при прибытии.
- **Куда записываются.** Planner сохраняет их в плане как `constraints` вместе с `reserve_l`, `max_detour_min` и `destination`. Trip получает их из `GET /internal/v1/plans/{id}` ([пример](../contracts/examples/plans-get-internal-25l.json)) и копирует в снимок StopMissed.
- **Чего нет.** `GET /v1/vehicles/{id}` для сервисного токена закрыт: лишний внутренний доступ к профилю не нужен.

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
  T->>TDB: BEGIN, route_version 1→2, status=replanning, pending_since=now(), INSERT outbox StopMissed.v1, COMMIT
  T-->>C: 202 status=replanning
  RT->>TDB: tx claim: UPDATE outbox SET claimed_until=now()+60 с, claim_id=мой WHERE … FOR UPDATE SKIP LOCKED, COMMIT
  RT->>MQ: publish persistent, ждать confirm (транзакции нет; heartbeat 5 с)
  MQ-->>RT: ack (publisher confirm)
  RT->>TDB: tx mark: UPDATE outbox SET published_at, claimed_until=NULL WHERE published_at IS NULL AND claim_id=мой
  MQ->>P: deliver StopMissed.v1 (manual ack)
  P->>PDB: tx1 INSERT plan_requests (trip_id, 2, 'StopMissed') ON CONFLICT, attempt+1 и lease_until=now()+15 с только при processing и истёкшем lease
  P->>P: расчёт (routing, vehicle, catalog по REST, X-On-Behalf-Of = owner_sub)
  P->>PDB: tx2 UPDATE plan_requests status=ready WHERE processing AND attempt=мой, план с геометрией, INSERT outbox PlanReady.v1, COMMIT
  P->>MQ: ACK StopMissed (только после COMMIT)
  RP->>MQ: publish PlanReady.v1, confirm
  MQ->>T: deliver PlanReady.v1
  T->>TDB: BEGIN, INSERT inbox, UPDATE trips … WHERE status='replanning' AND route_version=2, геометрия v2, INSERT plan_applications, COMMIT
  T->>MQ: ACK PlanReady
  C->>T: GET /v1/trips/{id}
  T-->>C: 200 status=awaiting_selection, route_version=2, варианты
```

Топология (предложение):
- exchange `frp.events` (topic, durable), ключи `trip.stop_missed.v1`, `planner.plan_ready.v1`;
- основные очереди `planner.stop_missed.v1`, `trip.plan_ready.v1` (durable, сообщения persistent, prefetch 4);
- **`.retry`** — отдельная очередь без потребителей. Её `x-dead-letter-exchange` возвращает истёкшее сообщение в основную очередь. Повтор — это **явная публикация копии** в `.retry` с per-message `expiration`, затем ACK оригинала (копия публикуется с publisher confirm до ACK; дубль при сбое между ними снимает дедуп). Задержки: 5 с после attempt 1, 30 с после attempt 2, 5 с для ветки «аренда занята» (попытка не считается), 30 с при недоступной planner_db (попытка не считается);
- **`.dlq`** — только для `reject(requeue=false)` неразбираемых сообщений: у основной очереди свой `x-dead-letter-exchange`, ведущий в `.dlq`.

**Ключ дедупликации** — `(trip_id, route_version, event_type)` с `event_type='StopMissed'`, **без версии**. Ключ описывает бизнес-факт «пересчёт версии N после пропуска», а не формат сообщения. Если в переходный период придут и `StopMissed.v1`, и `StopMissed.v2` об одном пропуске, второе найдёт тот же ключ и пересчёта не будет.

**tx1 у planner — захват с арендой.** В `plan_requests` есть `lease_until`, LEASE = 15 с (учебное значение, больше бюджета расчёта 8 с).

```sql
INSERT INTO plan_requests (trip_id, route_version, event_type, status, attempt, lease_until)
VALUES ($t, $v, 'StopMissed', 'processing', 1, now() + interval '15 s')
ON CONFLICT (trip_id, route_version, event_type) DO UPDATE
  SET attempt = plan_requests.attempt + 1, lease_until = now() + interval '15 s'
  WHERE plan_requests.status = 'processing' AND plan_requests.lease_until < now()
    AND plan_requests.attempt < 3
RETURNING attempt;
```

Исходы tx1:
- **Строка вернулась.** Этот экземпляр владеет попыткой `$my_attempt` и считает.
- **0 строк, статус конечный** (`ready`, `no_suitable_stations`, `failed`). Расчёта нет, `attempt` не меняется. Planner сбрасывает `published_at = NULL` у сохранённой строки outbox, relay публикует её повторно, затем ACK.
- **0 строк, `processing` со свежим `lease_until`.** Другой экземпляр считает прямо сейчас: копия в `.retry` с `expiration` 5 с без счёта попытки, ACK.
- **0 строк, `processing`, аренда просрочена, `attempt = 3`.** Три экземпляра подряд упали после tx1. `attempt` не увеличивается, расчёта нет. Огороженно, в одной транзакции:

  ```sql
  UPDATE plan_requests SET status='failed', reason='attempts_exhausted'
   WHERE <ключ> AND status='processing' AND attempt=3 AND lease_until < now();
  -- 1 строка → INSERT outbox PlanReady failed, attempt=3, reason attempts_exhausted
  ```

  Затем ACK. Итог: `attempt` никогда не больше 3, брошенных строк `processing` не остаётся.

**tx2 — fencing.** `UPDATE plan_requests SET status='ready', … WHERE trip_id=$t AND route_version=$v AND event_type='StopMissed' AND status='processing' AND attempt=$my_attempt`. Затем в той же транзакции план и строка outbox PlanReady.v1 (UNIQUE `(trip_id, route_version)` и UNIQUE `event_id`). Если обновилось 0 строк, аренду перехватил другой экземпляр: результат отбрасывается, лог `lost_lease`, ACK.

**Применение у trip (М4).** `UPDATE trips SET status=…, plan_id=…, … WHERE trip_id=$t AND status='replanning' AND route_version=$v` и `INSERT plan_applications` в одной транзакции. 0 обновлённых строк — игнор и лог `stale_plan_ready` или `duplicate_plan_ready`, затем ACK. Сторож делает то же самое: `UPDATE trips SET status='replan_failed' WHERE trip_id=$t AND status='replanning' AND route_version=$v AND pending_since < now() - interval '120 s'`.

**Геометрия нового плана.** PlanReady.v1 несёт `result.route`: `geometry_polyline` (encoded polyline, precision 5, от позиции снимка до финиша), `distance_m`, `duration_s`. У каждого кандидата и исключённой станции есть `offset_along_route_m` по этой геометрии. Станции позади получают 0. При применении trip в той же транзакции сохраняет геометрию и смещения как геометрию этой `route_version` и перепроецирует последнюю точку. Дальше `along_m` считается по ней, синхронного вызова planner нет. База оценки топлива `fuel_l_start` сбрасывается на `result.fuel_l` применённого PlanReady (снимок), иначе остаток откатился бы к старту v1. Если план к версии не применён (`replan_failed`), действуют геометрия и база топлива последнего применённого плана.

**Статус поездки по статусу плана — одно правило** для `POST /v1/trips` и для применения PlanReady:
- `stop_required` без выбранной станции → `awaiting_selection`, `watch_station_id` = первый кандидат впереди;
- `stop_required` с выбранной станцией → `active` («В пути»); бывает только при `POST /v1/trips` с `selected_station_id`, PlanReady станцию не выбирает;
- `reachable_without_stop` → `active` («Топлива хватает до финиша»), `watch_station_id = null`. Станции по пути можно посмотреть, автоматического пересчёта нет;
- `no_suitable_stations` → `no_suitable_stations`, доступен `POST /replan`;
- PlanReady `failed` → `replan_failed`.

**Повторы в planner.**
- **Ошибка или таймаут зависимости** — попытка не удалась.
  - При `attempt < 3` planner огороженно освобождает аренду: `UPDATE plan_requests SET lease_until=now() WHERE <ключ> AND status='processing' AND attempt=$my_attempt`. Затем публикует копию в `.retry` (`expiration` 5 с после attempt 1, 30 с после attempt 2) и делает ACK оригинала. Освобождение нужно, чтобы следующая доставка захватила строку сразу, не дожидаясь 15 с.
  - На третьей неудаче запись `failed` огорожена тем же условием, что tx2: `UPDATE plan_requests SET status='failed', reason=$code WHERE <ключ> AND status='processing' AND attempt=$my_attempt`, плюс PlanReady `failed`, `attempt=3` в outbox в той же транзакции, затем ACK. 0 строк — аренду перехватили: `lost_lease`, ACK.
- `completeness=partial` без подходящих станций считается неудачной попыткой и тоже уходит в retry. После третьей — `failed` с `partial_dependency_timeout` или `partial_dependency_failure`.
- `no_route` — постоянная ошибка: сразу `failed`, без повторов.
- planner_db недоступна (М10): записать попытку нельзя, поэтому копия в `.retry` с `expiration` 30 с **без счёта попыток**, ACK оригинала, сообщение не теряется. Такой цикл может длиться дольше 120 с, водителя защищает сторож trip (`replan_failed`). Поздний результат после восстановления будет проигнорирован условным UPDATE.
- **Худшее время до `failed`** (без периода недоступности planner_db):

  `T ≤ Σ_{k=1..3} max(B + d_k, LEASE + d_busy + R)`

  Здесь `B = 8 с` — бюджет расчёта; `d_1 = 5 с`, `d_2 = 30 с`, `d_3 = 0` — задержки повтора; `LEASE = 15 с`; `d_busy = 5 с` — шаг повтора при занятой аренде; `R` — перезапуск planner после падения (учебно 10 с). Первое слагаемое — неудача зависимости, второе — падение после tx1.

  Подстановка: `max(13, 30) + max(38, 30) + max(8, 30) = 30 + 38 + 30 = 98 с < 120 с` сторожа, плюс доли секунды на relay и доставку.

  Только отказы зависимости: `8 + 5 + 8 + 30 + 8 = 59 с`. Только падения: `3 × 30 = 90 с`. Если `R` больше 21 с, худшее время превысит 120 с. Тогда раньше сработает сторож (`replan_failed`), а поздний `failed` будет проигнорирован условным UPDATE.

## 4. Статусы поездки

| Из | Событие | В | route_version |
|---|---|---|---|
| — | `POST /v1/trips`: план `stop_required` без станции / `stop_required` со станцией / `reachable_without_stop` / `no_suitable_stations` | `awaiting_selection` (watch = первый кандидат) / `active` «В пути» / `active` «Топлива хватает до финиша» (watch = null) / `no_suitable_stations` | 1 |
| `awaiting_selection`, `active` | `PUT /selected-stop` (станция из текущего плана; в том числе при `reachable_without_stop`, если водитель всё же хочет заехать) | `active` «В пути» | без изменений |
| `active` | пропуск выбранной станции (раздел 5) | `replanning` | +1, `pending_since=now()` |
| `replanning` | PlanReady по тому же правилу: `stop_required` / `reachable_without_stop` / `no_suitable_stations` / `failed` | `awaiting_selection` / `active` «Топлива хватает до финиша» / `no_suitable_stations` / `replan_failed` | без изменений |
| `replanning` | сторож: 120 с от `pending_since` | `replan_failed` | без изменений |
| `replan_failed`, `no_suitable_stations` | `POST /replan` (`trigger=manual_retry`) | `replanning` | +1, `pending_since=now()` |
| `awaiting_selection` | пропуск `watch_station_id`: первый кандидат проехан без выбора (раздел 5) | `replanning` | +1, `pending_since=now()` |
| `replanning`, `replan_failed` | пропуск `watch_station_id` (раздел 5) | `replanning` | +1, `pending_since=now()`, результат старой версии устарел |
| `awaiting_selection`, `replanning`, `replan_failed` | отклонение (раздел 5) | `off_route` | без изменений |
| `active` | отклонение (раздел 5) | `off_route` | без изменений |
| `off_route` | `PUT /selected-stop` с новым `plan_id` из `POST /v1/plans` от текущей позиции | `active` | +1, новая геометрия |
| любой, кроме `completed` | финиш (детали вне B0) | `completed` | — |

Каждое повышение `route_version` выставляет `pending_since = now()`, сторож считает 120 с от него. В `awaiting_selection`, `replanning` и `replan_failed` пропуск проверяется по `watch_station_id`, в `active` — по выбранной станции. Отклонение проверяется во всех четырёх статусах.

## 5. Правило пропуска, отклонение и фильтр шума

Trip хранит геометрию маршрута текущей `route_version` и смещения станций последнего применённого плана (`offset_along_route_m`). Для версии 1 они приходят из синхронного плана, для следующих — из PlanReady.v1 (`result.route.geometry_polyline`). Смещение выбранной АЗС — `station_offset_m`. Для каждой точки вычисляется проекция на маршрут: `along_m` (сколько пройдено вдоль маршрута) и `cross_track_m` (удаление от линии).

Шум (точка не участвует в правилах, но сохраняется для журнала):
- `accuracy_m > 50`;
- `recorded_at` не позже последней принятой точки (повтор или перестановка); повтор того же `seq` возвращает прежний ответ;
- скачок со скоростью > 200 км/ч от предыдущей принятой точки;
- `along_m` меньше предыдущего более чем на 300 м (откат проекции).

**Пропуск остановки.** Подряд K = 2 принятые точки, у каждой `along_m ≥ station_offset_m + 500` и `cross_track_m ≤ 100`, при этом заезда не было (ни одной точки ближе 150 м к АЗС со скоростью < 5 км/ч). Две точки нужны, чтобы одна ошибочная проекция не вызвала пересчёт.

**Станции позади (В1).** В момент пропуска trip сам вычисляет `behind_station_ids` — все станции применённого плана (кандидаты и исключённые) с `offset_along_route_m < along_m` по маршруту **старой** версии — и кладёт их в StopMissed.v1 вместе с `source_plan_id`. Planner исключает станции по id с причиной `behind_position` и смещения старого маршрута сам не сравнивает: у него нет этой геометрии, а trip ей владеет.

**Слежение за станцией без выбора (`watch_station_id`).**
- **Определение.** Ближайшая впереди **станция-кандидат** (из `candidates`, не из `excluded`) последнего применённого плана, то есть с наименьшим `offset_along_route_m > along_m`.
- **Где действует.** В `awaiting_selection` (водитель ещё не выбрал), `replanning` и `replan_failed` (выбор сброшен при пропуске). В остальных статусах `watch_station_id = null`.
- **Условия пропуска** — те же, что у выбранной станции:
  - две подряд принятые точки после фильтра шума;
  - у каждой `along_m ≥ offset + 500`;
  - у каждой `cross_track_m ≤ 100`;
  - заезда не было.
- **Отклонение важнее.** Если две подряд точки имеют `cross_track_m > 150`, это `off_route`, а не пропуск, и в этих статусах тоже.
- **Срабатывание.** Trip в одной транзакции:
  - поднимает `route_version`;
  - выставляет `pending_since = now()` и `replanning`;
  - пишет StopMissed с `missed_station_id = watch_station_id` и расширенным `behind_station_ids`;
  - сдвигает указатель на следующий кандидат впереди.

  Каждая станция срабатывает не больше одного раза: после срабатывания она в `behind_station_ids` и позади точки. Значит, автоматических пересчётов на один применённый план не больше, чем у него кандидатов.
- **Кандидатов впереди нет** или план `reachable_without_stop` (тогда статус `active` и слежения нет вовсе): `watch_station_id = null`, автоматического пересчёта нет. В `replan_failed` водитель видит «Не удалось рассчитать маршрут» и кнопку повтора `POST /replan`.
- **Зачем в `awaiting_selection`.** Водитель проехал первый вариант, не выбрав его. Показанный список уже предлагает станцию позади, поэтому пересчёт запускается так же, как после пропуска выбранной.

**Отклонение от маршрута (В4).** Подряд 2 принятые точки с `cross_track_m > 150`. Trip ставит `status=off_route` и StopMissed **не** публикует: `along_m` вне маршрута не имеет смысла, а пересчёт от старого маршрута был бы неверен. Принятый путь: клиент вызывает синхронный `POST /v1/plans` от текущей позиции до прежнего финиша, затем `PUT /v1/trips/{id}/selected-stop` с `plan_id`, `station_id` и `expected_route_version`. Trip получает план через `GET /internal/v1/plans/{id}` (с `X-On-Behalf-Of`), проверяет владельца, поднимает `route_version` и заменяет геометрию. `trip_id` сохраняется, поэтому клиент продолжает опрашивать ту же поездку. `POST /replan` из `off_route` запрещён (409).

**Остаток топлива в точке** — оценка: `fuel_l_start − along_m / 1000 × consumption_l_per_100km / 100`, где `along_m` — по геометрии текущей версии. `fuel_l_start` — топливо из запроса плана для v1 и `result.fuel_l` применённого PlanReady для следующих версий. Если водитель прислал `fuel_l_manual`, берётся ручное значение и отсчёт идёт от этой точки. В `active` без выбранной станции (`reachable_without_stop`) правило пропуска не применяется, отклонение — да.

## 6. Трасса трёх GPS-точек и поздний ответ (учебная)

Вход: поездка из [примера 25 л](../contracts/examples/plans-post-25l.json) (`plan_id=4a5b…6c02`), выбрана `st-200` (`station_offset_m = 200 000`), старт 25 л в 08:00 +02:00, `consumption_l_per_100km = 7`, резерв 5 л, `max_detour_min = 10`, финиш на 400 000 м. Значения `along_m` и `cross_track_m` заданы как учебные результаты проекции, а не вычислены из координат.

| Шаг | Вход | Проекция | Решение trip | trip.status / route_version | Идентификаторы |
|---|---|---|---|---|---|
| 0 | `PUT /selected-stop st-200` | — | выбор сохранён | `active` / 1 | `trip_id=3b1f9c2e-8d47-4a6b-b0e1-5c2d7f9a6e13` |
| P1 | 45.7012, 27.1801, acc 12 м, 10:28:00 | along 199 400, cross 20 | до АЗС, счётчик 0 | `active` / 1 | `request_id=6a1b…a001` |
| P1' | 45.6390, 27.2410, acc 85 м, 10:31:00 | — | шум (точность), счётчик не меняется | `active` / 1 | `request_id=6a1b…a002` |
| P2 | 45.6905, 27.1858, acc 15 м, 10:33:00 | along 200 650, cross 30 | прошёл +650 ≥ +500, счётчик 1 | `active` / 1 | `request_id=6a1b…a003` |
| P3 | 45.6850, 27.1890, acc 10 м, 10:36:00 | along 201 300, cross 25 | счётчик 2 → пропуск; `behind_station_ids` = st-100, st-120, st-150, st-170, st-200; одна транзакция: версия 2, `replanning`, outbox StopMissed.v1 | `replanning` / 2 | `request_id=6a1b…a004`, `event_id=7f3c2a10-5b8e-4c1d-9a2f-1e6b0c4d8a01` |
| E1 | relay → RabbitMQ (confirm) → planner | — | `plan_requests (trip, 2, 'StopMissed')` attempt 1, расчёт, план + outbox PlanReady.v1, ACK | `replanning` / 2 | `causation_event_id=7f3c…8a01`, `request_id` тот же |
| E2 | PlanReady.v1 → trip | — | условный UPDATE для версии 2 прошёл, `plan_applications (trip, 2)`; геометрия v2 сохранена, P3 перепроецирована (`along_m=0`), `watch_station_id=st-240` (offset 38 500) | `awaiting_selection` / 2 | `event_id=c2d4e6f8-1a3b-4c5d-8e7f-9a0b1c2d3e04`, `plan_id=9e8d7c6b-…7c61` |
| G | `GET /v1/trips/{id}` | — | клиент видит 2 варианта | `awaiting_selection` / 2 | новый `request_id` клиента |

Снимок в StopMissed.v1: позиция P3, `fuel_l = 10.909` (25 − 201.3 × 0.07, оценка), цель — финиш, оставшийся путь 198 700 м, ограничения `reserve_l=5`, `max_detour_min=10`, `fuel_type=petrol`, `tank_l=50`, `consumption_l_per_100km=7`, пропущенная `st-200`, `source_plan_id`, `behind_station_ids`. Полные тела — [event-StopMissed.v1.json](../contracts/examples/event-StopMissed.v1.json), [event-PlanReady.v1.json](../contracts/examples/event-PlanReady.v1.json), [trips-positions-post-p3.json](../contracts/examples/trips-positions-post-p3.json), [trips-get-after-replan.json](../contracts/examples/trips-get-after-replan.json).

Результат от P3 (запас 84 414.29 м): `st-240` через 38 700 м, остаток 8.200 л, график неизвестен; `st-260` через 58 700 м, 6.800 л; `st-2858` через 84 500 м — 4.994 л < 5, исключена. `st-200` попала в коридор нового маршрута (1.3 км позади), но исключена по id с `behind_position`.

Альтернативные исходы той же версии:
- водитель на P3 ввёл вручную 6.4 л: запас 20 000 м, впереди всё дальше → PlanReady `no_suitable_stations`, `all_beyond_range` → trip `no_suitable_stations` ([событие](../contracts/examples/event-PlanReady.v1-no-suitable.json), [поездка](../contracts/examples/trips-get-no-suitable.json));
- три неудачные попытки → PlanReady `failed` ([событие](../contracts/examples/event-PlanReady.v1-failed.json)) → `replan_failed`.

### Сценарий B: ответ для v2 приходит, когда ждём v3

Та же поездка `3b1f…6e13` и та же точка P3. Для v2 план так и не применён, поэтому `along_m` для P4, P5 и снимок v3 считаются по геометрии последнего применённого плана — v1. Planner остановлен с 10:36 до 10:59:40, StopMissed v2 ждёт в очереди без ACK.

| Шаг | Время | Вход | Решение trip | trip.status / route_version | Идентификаторы |
|---|---|---|---|---|---|
| P3 | 10:36:00 | пропуск st-200 (как выше) | версия 2, StopMissed v2 в outbox, `watch_station_id=st-240` | `replanning` / 2 | StopMissed `7f3c…8a01` |
| W | 10:38:01 | сторож: 120 с без ответа | `UPDATE … WHERE status='replanning' AND route_version=2` → 1 строка | `replan_failed` / 2 | `last_error.code=replan_timeout` ([пример](../contracts/examples/trips-get-replan-failed.json)) |
| P4 | 10:58:40 | along 240 350 ≥ 239 800 + 500 по **геометрии v1** (для v2 план не применён) | счётчик пропуска st-240 = 1 | `replan_failed` / 2 | — |
| P5 | 10:59:00 | along 240 600, acc 9 м | счётчик 2 → пропуск st-240: версия 3, `replanning`, `pending_since=10:59:01`, StopMissed v3 (`source_plan_id` — план v1) (`behind_station_ids` + st-240, `fuel_l=8.158`) | `replanning` / 3 | StopMissed `a7b8…9c03` ([пример](../contracts/examples/event-StopMissed.v1-v3.json)), `request_id=6a1b…b006` |
| E-v2 | 10:59:44 | planner ожил, посчитал v2 (attempt 1: до остановки сообщение не было взято в работу) → PlanReady v2 со своим `plan_id=9e8d…7c64` (в основном сценарии v2 — другой план `…7c61`) | `UPDATE … WHERE status='replanning' AND route_version=2`, а в строке 3 → **0 строк**: лог `stale_plan_ready`, ACK, поездка не меняется | `replanning` / 3 | PlanReady `f1a2…e7f8` ([пример](../contracts/examples/event-PlanReady.v1-stale-v2.json)) |
| E-v3 | 10:59:48 | PlanReady v3 | `… AND route_version=3` → 1 строка, `plan_applications (trip, 3)`, геометрия v3 от P5, `watch_station_id=st-260` ([итог](../contracts/examples/trips-get-v3-awaiting.json)) | `awaiting_selection` / 3 | PlanReady `b8c9…0d04` ([пример](../contracts/examples/event-PlanReady.v1-v3.json)), вариант st-260: 19 400 м, 6.800 л |
| E-v3' | 10:59:50 | тот же PlanReady v3 повторно | inbox по `event_id` + условный UPDATE → 0 строк, лог `duplicate_plan_ready` | `awaiting_selection` / 3 | — |

```mermaid
sequenceDiagram
  autonumber
  participant C as Клиент
  participant T as trip
  participant MQ as RabbitMQ
  participant P as planner
  C->>T: P3 (пропуск st-200)
  T->>MQ: StopMissed v2 (через outbox)
  Note over P: planner остановлен
  T->>T: сторож 120 с, версия 2 → replan_failed
  C->>T: P4, P5 (пропуск st-240)
  T->>MQ: StopMissed v3, trip = replanning v3
  Note over P: planner снова работает
  MQ->>P: StopMissed v2
  P->>MQ: PlanReady v2 (лишнее вычисление допустимо)
  MQ->>T: PlanReady v2
  T->>T: UPDATE … route_version=2, в строке 3 → 0 строк, stale_plan_ready, ACK
  MQ->>P: StopMissed v3
  P->>MQ: PlanReady v3
  MQ->>T: PlanReady v3
  T->>T: UPDATE … route_version=3 → 1 строка, awaiting_selection
  C->>T: GET /v1/trips/{id}
  T-->>C: 200 route_version=3, вариант st-260
```

**Правило.** Повтор вычисления допустим: v2 посчитан, хотя уже не нужен, а один ключ может считаться повторно после сбоя. Второй применённый результат недопустим: для одной `route_version` применяется не больше одного PlanReady, и только пока эта версия ожидает (`status='replanning'`). Результат старой версии не применяется никогда. Отсюда ожидаемое в #7: `plan_applications` для trip содержит версии 2 или 3 не более чем по одному разу, в сценарии B — только 3.

### Что видит клиент

| Состояние | `status` | `display.status_text` | Пример |
|---|---|---|---|
| ожидание | `replanning` | «Идёт пересчёт» | [trips-get-replanning.json](../contracts/examples/trips-get-replanning.json) |
| успех | `awaiting_selection` | «Выберите АЗС» + варианты | [trips-get-after-replan.json](../contracts/examples/trips-get-after-replan.json) |
| ошибка | `replan_failed` | «Не удалось рассчитать маршрут» + `last_error` | [trips-get-replan-failed.json](../contracts/examples/trips-get-replan-failed.json) |
| нет вариантов (отдельно от ошибки) | `no_suitable_stations` | «Подходящих АЗС нет» + причина | [trips-get-no-suitable.json](../contracts/examples/trips-get-no-suitable.json) |

## 7. Отказы и логические дыры (разбор на бумаге, проверка — #7)

Различаем: **повтор вычисления** — planner посчитал тот же `(trip_id, route_version, 'StopMissed')` второй раз после сбоя. Это допустимо, наружу уходит один результат. **Двойное применение плана** — trip дважды изменил поездку для одной версии или применил план старой версии. Это дефект.

| Сценарий | Что происходит | Ожидаемое состояние |
|---|---|---|
| planner упал после COMMIT tx2 до ACK | повторная доставка StopMissed; tx1 видит конечный статус, `attempt` не растёт, сохранённой строке outbox сбрасывается `published_at`, тот же `event_id` уходит снова | одна строка ключа, один план; trip отбрасывает дубль через inbox |
| planner упал во время расчёта (до tx2) | повторная доставка; пока `lease_until` свежий — копия в `.retry` (5 с) без счёта; после истечения tx1 захватывает: `attempt` 1 → 2, расчёт заново | повтор вычисления, допустимо |
| planner трижды падает после tx1 | каждый раз строка остаётся `processing` с арендой; следующая доставка ждёт её истечения (копии в `.retry` по 5 с), затем захват `attempt` 2, 3; после третьего падения tx1 видит `attempt=3` и просроченную аренду | огороженно `status=failed`, `reason=attempts_exhausted`, PlanReady `failed` `attempt=3`, ACK; `attempt` не больше 3; trip → `replan_failed` |
| два экземпляра planner получили одно сообщение (повторная доставка во время расчёта) | первый захватил аренду (`attempt=1`, `lease_until` +15 с); второй видит `processing` со свежим lease → копия в `.retry` (5 с) без счёта. Если первый не успел за 15 с, второй перехватывает (`attempt=2`); tx2 первого с `attempt=1` обновляет 0 строк → `lost_lease`, результат отброшен | одна строка `ready`, одна строка outbox (UNIQUE `(trip_id, route_version)`), один PlanReady |
| relay trip опубликовал, но упал до `published_at` | StopMissed уйдёт второй раз с тем же `event_id` | planner: конфликт ключа → сохранённый результат; один план |
| PlanReady пришёл дважды | inbox по `event_id`; при другом `event_id` условный UPDATE обновит 0 строк (статус уже не `replanning`), UNIQUE `plan_applications (trip_id, 2)` — вторая защита | одно применение, второе — лог `duplicate_plan_ready` |
| запоздалый PlanReady для `route_version=1`, когда в trip уже 2 | условный UPDATE: 0 строк | игнор, лог `stale_plan_ready`, ACK |
| PlanReady v2 приходит, когда ждём v3 (сценарий B) | `UPDATE … WHERE status='replanning' AND route_version=2` при строке с версией 3 → 0 строк | игнор, `stale_plan_ready`, ACK; затем v3 применяется один раз |
| routing недоступен при пересчёте | attempt 1 и 2 через `.retry`; на 3-й PlanReady `failed`, `attempt=3` | trip `replan_failed`; клиент видит «Не удалось рассчитать маршрут» и может вызвать `POST /replan` |
| часть объездов не посчитана, подходящих нет | неудачная попытка → retry; после 3 → `failed` `partial_dependency_*` | не выдаётся ложное «АЗС нет» |
| все станции проверены, ни одна не подходит | PlanReady `no_suitable_stations`, `completeness=complete` | trip `no_suitable_stations`, текст «Подходящих АЗС нет» и причина |
| planner_db недоступна | копия в `.retry` (30 с) без счёта попыток | сторож через 120 с → `replan_failed`; поздний результат игнорируется |
| сообщение не проходит схему или неизвестная версия | reject без requeue → `.dlq`, лог с `event_id` | trip остаётся `replanning` до сторожа |
| брокер недоступен долго | outbox копится в trip_db; сторож → `replan_failed` | водитель не ждёт бесконечно |
| пропущенная станция снова предложена | trip передаёт `behind_station_ids`, planner исключает по id | `st-200` в `excluded` с `behind_position` |
| клиент подделал `X-On-Behalf-Of` | шлюз удаляет заголовок; без сервисного токена сервис его игнорирует и берёт `sub` из пользовательского JWT | нельзя действовать от имени другого пользователя |
| чужой `vehicle_id` в `POST /v1/plans` | planner → vehicle с `X-On-Behalf-Of`; vehicle проверяет владельца | 404 `vehicle_not_found`, как для несуществующего |
| чужой `plan_id` в `POST /v1/trips` или `PUT /selected-stop` | trip → planner `GET /internal/v1/plans/{id}` с `X-On-Behalf-Of` | 404 `plan_not_found` |

Как это будет доказано в #7 (B6): по API — после повторной доставки `GET /v1/trips/{id}` возвращает тот же `plan_id` и `route_version`. По БД — `SELECT count(*) FROM plan_requests WHERE trip_id=… AND route_version=2` = 1 в planner_db и `SELECT count(*) FROM plan_applications WHERE trip_id=… AND route_version=2` = 1 в trip_db. В логах trip есть `duplicate_plan_ready` или `stale_plan_ready` с тем же `request_id`. Сейчас это только описание.

## 8. Детали к ADR

### 8.1 Хранение (к ADR 0001)

- **Оценка памяти, не замер.** Экземпляр PostgreSQL с `shared_buffers=128MB` под учебной нагрузкой занимает порядка 100–200 МиБ. Пять экземпляров — около 0.5–1.0 ГиБ, один общий с `shared_buffers=256MB` — около 0.3–0.4 ГиБ. Главный потребитель памяти, вероятно, OSRM. **Замер B1** (`docker stats`, простой, Mac mini M4): один общий сервер с `shared_buffers=128MB` и пятью пустыми БД — 25 МиБ; вся платформа B1 (postgres, rabbitmq, auth, vehicle, шлюз) — около 220 МиБ. Под нагрузкой и с данными каталога число вырастет, повторить замер в B2 и B8 ([infra/README.md](../infra/README.md)).
- **Роли.** `REVOKE CONNECT ON DATABASE … FROM PUBLIC`, `GRANT CONNECT` своей роли. PostGIS создаётся только в `catalog_db`. SELECT по таблице другой БД из своего подключения в PostgreSQL невозможен, поэтому B1 проверяет отказ CONNECT: `psql "dbname=trip_db user=planner_svc"` → `FATAL: permission denied for database "trip_db"`, `DETAIL: User does not have CONNECT privilege.` Внутри своей БД у чужих ролей нет прав (`\dp`, `information_schema.table_privileges`).
- **Общий отказ.** trip_db и planner_db падают вместе, сторож тоже ждёт восстановления. После него выигрывает первый условный UPDATE: PlanReady или сторож. Водитель до восстановления видит 503 на `GET /v1/trips/{id}`.

### 8.2 Пересчёт (к ADR 0002)

- **Бюджет синхронного расчёта и таймауты** — раздел 2.
- **Ключ, tx1 с арендой `lease_until`, tx2 с fencing по `attempt`, повторная публикация сохранённого outbox, условное применение, повторы, planner_db недоступна** — раздел 3.
- **Слежение `watch_station_id` и геометрия новой версии** — разделы 3 и 5.
- **Сценарий «v2 при ожидании v3»** — раздел 6.
- **Полная таблица отказов** — раздел 7.
- **Оценки.** Задержка до экрана при очереди: расчёт + интервал relay 0.5 с + опрос клиента 2 с ≈ 1–5 с. Объём кода: outbox и relay в двух сервисах, inbox, таблица ключей, retry/DLQ, сторож — 400–600 строк без тестов. Обе цифры — оценки.
- **Как проверить в #7.** Повторная публикация StopMissed; сбой planner между COMMIT и ACK (точка сбоя по переменной окружения в тестовой сборке); задержка planner до StopMissed v3; ручной PlanReady для старой версии; остановка routing до исчерпания попыток. Доказательство — `GET /v1/trips/{id}` и счётчики `plan_requests` и `plan_applications`.

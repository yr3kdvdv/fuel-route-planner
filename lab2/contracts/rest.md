# REST шести сервисов · v1

**Источник истины — OpenAPI 3.1** в [openapi/](openapi/): `common.v1.json` и по файлу на сервис. Этот документ — человекочитаемое резюме. При расхождении прав OpenAPI, а этот файл исправляется в том же PR. Общие правила (единицы, округление, ошибки, доступ, `X-On-Behalf-Of`, `X-Request-ID`, `/health`, `/ready`, порты) — в [README.md](README.md).

- «Внешний» — вызывается клиентом через шлюз с пользовательским токеном.
- «Внутренний» — только между сервисами с сервисным токеном. Все такие пути начинаются с `/internal/v1/`, шлюз их не публикует. Если вызов делается ради пользователя, к нему добавляется `X-On-Behalf-Of: <sub>`.
- Единственное исключение — `POST /v1/range` у vehicle. Он внешний (через шлюз, пользовательский токен, владелец = `sub`) и одновременно внутренний для planner (напрямую, сервисный токен, `X-On-Behalf-Of` обязателен при `vehicle_id`, иначе 400 `on_behalf_of_required`).
- Все ответы содержат заголовок `X-Request-ID`. Ошибки 401, 503 и 400 возможны везде и в таблицах не повторяются.

## import

| Метод и путь | Кто | Вход | Выход | Ошибки |
|---|---|---|---|---|
| `POST /v1/imports` | внешний, роль `admin` | `{"region": "romania", "source": "geofabrik", "source_url": "…/romania-latest.osm.pbf"}` | 202 `{"import_id", "status": "queued"}` | 403 нет роли; 409 импорт региона уже идёт; 422 неизвестный регион |
| `GET /v1/imports/{id}` | внешний, роль `admin` | — | 200 `{"import_id", "region", "status": "queued|running|succeeded|delivery_failed|failed", "source_checksum", "stats": {"seen", "created", "updated", "unchanged", "invalid", "fuel_inferred", "deleted", "delivered"}, "delivery_attempts", "last_error", "dataset": {"source", "source_url", "version", "data_timestamp", "license", "attribution", "size_bytes", "test_data"} | null, "created_at", "finished_at"}` | 403; 404 |

Повтор той же выгрузки (тот же `source_checksum`) даёт `created=0`, `updated=0`. Каждая поставка передаёт все живые станции региона и неподтверждённые удаления (`stats.deleted`), поэтому повтор после отказа не требует файла и чинит потерю данных в catalog. `dataset` — происхождение: источник, версия, дата данных, лицензия ODbL-1.0, атрибуция, `test_data` для выборки `test-*`. `fuel_inferred` — станции известной сети, которым бензин и/или дизель выведены по сети: только у станций без единого `fuel:*=yes`; явное `fuel:diesel=no` / `fuel:octane_95=no` убирает этот вид, а станции лишь с неподдерживаемыми `fuel:*=yes` (e85, electricity, octane) отклоняются как `unsupported_fuel_types` ([services/import/README.md](../services/import/README.md)). Ключ станции — `(osm_type, osm_id)`. Изменения передаются в catalog пачками через `POST /internal/v1/stations/batch`. Отказ catalog → задание `delivery_failed` с повтором поставки, своя БД цела. Повтор безопасен: catalog идемпотентен по `(osm_type, osm_id)`. `failed` — ошибка разбора самой выгрузки.

Проверки: `GET /health`, `GET /ready`.

## catalog

| Метод и путь | Кто | Вход | Выход | Ошибки |
|---|---|---|---|---|
| `GET /v1/stations?bbox=min_lon,min_lat,max_lon,max_lat&fuel_type=&brand=&limit=` | внешний | bbox не больше 2°×2° (учебный лимит), `limit` ≤ 500 | 200 `{"stations": [Station], "truncated": false}` | 422 bbox слишком велик или перевёрнут |
| `GET /v1/stations?lat=&lon=&radius_m=&fuel_type=&brand=&limit=` | внешний | `radius_m` 1…50 000 | 200 `{"stations": [Station + "distance_m" (по прямой)]}` | 422 одновременно bbox и радиус |
| `GET /v1/stations/{id}` | внешний | — | 200 Station | 404 |
| `POST /internal/v1/stations/corridor` | внутренний (planner) | `{"geometry": {"type": "LineString", "coordinates": [[lon, lat], …]}, "buffer_m": 2000, "fuel_type": null, "limit": 50}` | 200 `{"stations": [Station + "offset_along_route_m", "distance_from_line_m"]}` | 422 геометрия пустая |
| `POST /internal/v1/stations/batch` | внутренний (import) | `{"import_id", "upserts": [Station], "deletes": [{"osm_type", "osm_id"}]}`, до 1000 в каждом списке | 200 `{"created", "updated", "unchanged", "deleted"}` | 403 `forbidden_role` — сервис не из `CATALOG_BATCH_CALLERS`; 422 дубль ключа в пачке или больше 1000 |

`Station`: `station_id`, `osm_type`, `osm_id`, `name`, `brand`, `location {lat, lon}`, `fuel_types []`, `opening_hours` (строка OSM или `null`), `timezone` (IANA).

Границы включены: станция с `distance_m = radius_m` или `distance_from_line_m = buffer_m` попадает в ответ, сравнение — по тому же неокруглённому числу, что получает клиент. `station_id` выводится из ключа источника: `st-node-42`, `st-way-42`.

Planner запрашивает коридор **без** фильтра топлива, чтобы объяснить исключение «чужое топливо». Отсев по топливу идёт до вызовов routing. `distance_from_line_m` (по прямой до линии маршрута) и `offset_along_route_m` нужны только для отбора кандидатов, а не для достижимости. Пример: `st-120` в 150 м от трассы, но объезд 13 мин.

Проверки: `GET /health`, `GET /ready`.

## routing

Нет постоянной БД. Ходит в OSRM (`OSRM_URL`), таймаут **2.5 с** на вызов OSRM. Внутри `/internal/v1/detours` вызовы OSRM по станциям идут параллельно, поэтому весь вызов укладывается в таймаут planner → routing 3 с.

| Метод и путь | Кто | Вход | Выход | Ошибки |
|---|---|---|---|---|
| `POST /internal/v1/routes` | внутренний (planner) | `{"origin": {lat, lon}, "destination": {lat, lon}}` | 200 `{"distance_m", "duration_s", "geometry": GeoJSON LineString}` | 404 `code=no_route` (точка вне графа или нет связи); 422 `validation_failed` (координаты вне диапазона, нет поля); 502 `osrm_error`; 504 `osrm_timeout` |
| `POST /internal/v1/detours` | внутренний (planner) | `{"origin", "destination", "stations": [{"station_id", "location"}]}` (≤ 25 станций) | 200 `{"base": {"distance_m", "duration_s"}, "results": [{"station_id", "status": "ok|no_route|error|timeout", "distance_to_station_m", "duration_to_station_s", "distance_via_station_m", "duration_via_station_s", "detour_s"}]}` | 422 `validation_failed` (0 или > 25 станций, повтор `station_id`) или `no_route` базового пути; 502 `osrm_error` / 504 `osrm_timeout` — отказ базового пути. Отказ по одной станции — 200 и её `status` |

`detour_s = duration_via_station_s − base.duration_s` — разница двух маршрутов от одной точки до одного финиша. Оба значения возвращаются, чтобы проверка была воспроизводимой. Маршрут через станцию — один запрос к OSRM с точками старт; станция; финиш: первый участок (`legs[0]`) даёт `*_to_station_*`, итог — `*_via_station_*`. Числа не округляются; `detour_s` считается по десятичной записи JSON-чисел OSRM (11580.3 − 10800.1 = 780.2). Точка дальше `ROUTING_MAX_SNAP_M` (1000 м) от дороги — вне графа, `no_route`. Пример — [detours-post-180-193.json](examples/detours-post-180-193.json).

Проверки: `GET /health`, `GET /ready`.

## vehicle

| Метод и путь | Кто | Вход | Выход | Ошибки |
|---|---|---|---|---|
| `GET /v1/vehicle-models?make=&model=&year=` | внешний | фильтры | 200 `{"models": [{"model_id", "make", "model", "year", "engine", "fuel_type", "tank_l", "consumption_l_per_100km"}]}` | 400 неизвестный или повторённый параметр, `year` не целое; 422 `year` вне 1950–2100 |
| `POST /v1/vehicles` | внешний | `{"model_id"}` или ручной `{"fuel_type", "tank_l", "consumption_l_per_100km", "label"}`; можно `model_id` + исправленные поля | 201 Vehicle (`vehicle_id`, поля, `source: "catalog|manual|catalog_edited"`) | 422 `consumption_l_per_100km ≤ 0`, `tank_l ≤ 0`; 404 `model_id` |
| `GET /v1/vehicles/{id}`, `PATCH /v1/vehicles/{id}` | внешний, владелец | — / изменяемые поля | 200 Vehicle | 404 нет или чужой; 422 |
| `POST /v1/range` | внешний через шлюз и внутренний (planner: сервисный токен + `X-On-Behalf-Of`) | `{"fuel_type", "tank_l", "consumption_l_per_100km", "reserve_l", "fuel": {"fuel_l"} | {"fuel_pct"} | {"full_tank": true}, "distances_m": [200000, 285800]}` или `"vehicle_id"` вместо параметров автомобиля (смешивать нельзя; planner при явном `vehicle` в своём запросе всегда передаёт `fuel_type`) | 200 `{"fuel_l", "available_l", "range_m", "arrivals": [{"distance_m", "fuel_at_arrival_l", "reachable"}], "estimate": true, "display": {"range": "≈286 км"}, "vehicle": {"vehicle_id", "fuel_type", "tank_l", "consumption_l_per_100km"}}` | 403 `on_behalf_not_allowed`; 404 `vehicle_not_found` — нет или чужой; 422 расход 0, топливо < 0 или > бака, два способа ввода топлива, резерв < 0 |

**Владелец `vehicle_id`.** Для внешнего вызова это `sub` пользовательского JWT. Для внутреннего — `X-On-Behalf-Of`, и только при валидном сервисном токене. Внутренний вызов с `vehicle_id` без `X-On-Behalf-Of` — 400. Чужой профиль — скрывающий 404 `vehicle_not_found`, в логе `owner_mismatch`.

`range_m = max(0, fuel_l − reserve_l) / consumption_l_per_100km × 100 000`; `fuel_at_arrival_l = fuel_l − distance_m / 1000 × consumption_l_per_100km / 100`; `reachable = fuel_at_arrival_l ≥ reserve_l` (сравнение без округления). Эталоны — `lab2/tests/range-cases.json`.

Проверки: `GET /health`, `GET /ready`.

## planner

| Метод и путь | Кто | Вход | Выход | Ошибки |
|---|---|---|---|---|
| `POST /v1/plans` | внешний | см. ниже | 200 Plan | 404 `vehicle_not_found`; 422 ввод или `no_route`; 502 `routing_error`/`catalog_error`/`vehicle_error`/`partial_dependency_failure`; 504 `routing_timeout`/…/`partial_dependency_timeout` |
| `GET /v1/plans/{id}` | внешний, владелец | — | 200 Plan | 404 нет или чужой |
| `GET /internal/v1/plans/{id}` | внутренний (trip, с `X-On-Behalf-Of`) | — | 200 InternalPlan: Plan + обязательные `route.geometry`, `offset_along_route_m` всех станций, `constraints {fuel_type, tank_l, consumption_l_per_100km, reserve_l, max_detour_min, timezone}`, `destination {lat, lon}` | 403 `on_behalf_not_allowed`; 404 `plan_not_found` — нет или владелец ≠ `X-On-Behalf-Of` |

Асинхронный вход — StopMissed.v1, выход — PlanReady.v1 (см. [ADR 0002](../docs/adr/0002-recalculation.md)). Все вызовы planner → vehicle при пересчёте идут с `X-On-Behalf-Of = owner_sub` из события.

**Таймауты и бюджет (учебные).** Худший случай укладывается в общий бюджет 8 с:
- сначала параллельно planner → vehicle (2 с) и planner → routing `/internal/v1/routes` (3 с): до 3 с;
- затем planner → catalog, коридор: 2 с;
- затем одна волна объездов: не более 4 параллельных пакетов `/internal/v1/detours`, 3 с;
- итого 3 + 2 + 3 = 8 с.

**Запрос `POST /v1/plans`:** `origin`, `destination` (`{lat, lon}`), `departure_at`, `vehicle_id` **или** `vehicle {fuel_type, tank_l, consumption_l_per_100km}`, `fuel` (`{"fuel_l"}` | `{"fuel_pct"}` | `{"full_tank": true}`), `reserve_l`, `max_detour_min`, необязательно `corridor_buffer_m` (по умолчанию 2000). Поле `owner_id` запрещено (400).

**Ответ Plan:**

- `plan_id`, `created_at`, `status`: `reachable_without_stop` | `stop_required` | `no_suitable_stations`. `reason` (`code`, `message`) обязателен при `no_suitable_stations`, в остальных случаях `null`.
- `completeness`: `complete` | `partial`; при `partial` — `unchecked_station_ids`. **200 с `partial` бывает только при хотя бы одном подходящем варианте.** Если подходящих нет, а часть станций не проверена, ответ — 504 `partial_dependency_timeout` (была хотя бы одна причина-таймаут) или 502 `partial_dependency_failure` (только ошибки). `no_suitable_stations` при `partial` не выдаётся.
- `route`: `distance_m`, `duration_s`. `fuel`: `fuel_l`, `reserve_l`, `range_m`, `fuel_at_destination_l` (отрицательное значение значит «не хватает»), `estimate: true`.
- `candidates[]` — подходящие станции в порядке сортировки; при `reachable_without_stop` — станции по пути для просмотра. Поля: `rank`, `station_id`, `name`, `brand`, `location`, `fuel_types`, `offset_along_route_m`, `distance_from_line_m`, `distance_to_station_m`, `duration_to_station_s`, `arrival_at`, `timezone`, `opening_hours`, `hours_status`, `fuel_at_arrival_l`, `base_duration_s`, `duration_via_station_s`, `detour_s`, `distance_via_station_m`, `after_refuel_reaches_destination`, `warnings[]`, `explanation`, `display`.
- `excluded[]` — `station_id`, `reasons[]`, `offset_along_route_m` и числа, на которых принято решение.

**Правила отбора** (все сравнения неокруглённые):

0. Пересчёт по StopMissed.v1: станции из `behind_station_ids` события исключаются **по id** с `behind_position`. Planner смещения старого маршрута не сравнивает, их вычисляет trip (см. [architecture.md, раздел 5](../docs/architecture.md#5-правило-пропуска-отклонение-и-фильтр-шума)).
1. Топливо: тип водителя ∈ `fuel_types`, иначе `fuel_type_mismatch` (до вызова routing).
2. Достижимость по дороге: `fuel_at_arrival_l ≥ reserve_l`, иначе `below_reserve_at_arrival`.
3. Объезд: `detour_s ≤ max_detour_min × 60`, иначе `detour_exceeds_limit`.
4. График на `arrival_at` в зоне станции:
   - `hours_status = open` → станция допускается;
   - `closed` → исключается с `closed_at_arrival`; если закрытие удалось установить, станция исключается всегда;
   - `unknown` (нет `opening_hours` или строка не разобрана) → допускается с `warnings: ["hours_unknown"]` и пометкой «график неизвестен».

   `unknown` не считается «открыто»: в карточке нет слова «открыто», есть предупреждение, а `explanation` советует уточнить. Сортировка `hours_status` не учитывает, чтобы не скрывать единственный близкий вариант.
5. Сортировка (стабильная): `detour_s` ↑, затем `distance_to_station_m` ↑, затем `station_id` ↑.
6. `after_refuel_reaches_destination`: `(tank_l − reserve_l) × 100 000 / consumption ≥ distance_via_station_m − distance_to_station_m`. Если нет — предупреждение `refuel_not_enough_to_destination`.

**`reason.code` при `no_suitable_stations` (М9).** Значения: `no_stations_in_corridor` | `no_matching_fuel` | `all_beyond_range` | `all_exceed_detour` | `all_closed_at_arrival` | `mixed`. Выбор по порядку:
1. Станции с `behind_position` не учитываются. Если в коридоре ничего не осталось — `no_stations_in_corridor`.
2. Если у всех оставшихся `fuel_type_mismatch` — `no_matching_fuel`.
3. Иначе берётся множество M станций с подходящим топливом. Если у **каждой** из M есть `below_reserve_at_arrival` — `all_beyond_range`. Иначе, если у каждой есть `detour_exceeds_limit` — `all_exceed_detour`. Иначе, если у каждой есть `closed_at_arrival` — `all_closed_at_arrival`. Порядок «запас → объезд → график»: выбирается причина, которую водитель не исправит, ослабив другой фильтр.
4. Иначе — `mixed`, у каждой станции свои причины.

Пример `all_beyond_range` — 6 л: у всех бензиновых станций `below_reserve_at_arrival`, у части есть и вторая причина.

`PlanReady.v1` повторяет эти правила (у кандидата обязательны `location`, `hours_status` только `open` или `unknown`) и добавляет геометрию нового маршрута: `result.route.geometry_polyline` (encoded polyline, precision 5, от позиции снимка до финиша), `distance_m`, `duration_s`, а также `offset_along_route_m` у каждого кандидата и исключённой станции (по новой геометрии, станции позади — 0). Верхний `status` равен `ready` | `no_suitable_stations` | `failed`, отдельно идут `completeness` и `reason.code` из перечня схемы. `partial` без подходящих в асинхронном пути не публикуется, а считается неудачной попыткой: retry, после 3 попыток `failed`.

Примеры: [полный бак](examples/plans-post-full-tank.json), [25 л](examples/plans-post-25l.json), [19 л — ровно 5 л](examples/plans-post-19l-boundary.json), [подходящих нет](examples/plans-post-no-suitable.json), [422 бак](examples/plans-post-fuel-exceeds-tank-422.json), [404 чужой vehicle_id](examples/plans-post-foreign-vehicle-404.json), [504 routing](examples/plans-post-routing-timeout-504.json).

Проверки: `GET /health`, `GET /ready`.

## trip

| Метод и путь | Кто | Вход | Выход | Ошибки |
|---|---|---|---|---|
| `POST /v1/trips` | внешний | `{"plan_id", "selected_station_id"?}` | 201 Trip, `route_version=1`; статус по правилу ниже: `awaiting_selection`, `active` или `no_suitable_stations` | 404 `plan_not_found` (нет или чужой — trip спрашивает planner с `X-On-Behalf-Of`); 422 станции нет среди `candidates`; 502/504 planner |
| `PUT /v1/trips/{id}/selected-stop` | внешний, владелец | `{"station_id", "expected_route_version", "plan_id"?}` | 200 Trip, `status=active` | 404; 409 версия не совпала или статус не допускает; 422 станции нет в плане |
| `POST /v1/trips/{id}/positions` | внешний, владелец | `{"seq", "lat", "lon", "accuracy_m", "recorded_at", "fuel_l_manual"?}` | 200 Trip (202, если начат пересчёт), `position_result`: `accepted|noise|duplicate`, `miss_counter` | 404; 409 поездка завершена; 422 координаты |
| `POST /v1/trips/{id}/replan` | внешний, владелец | `{"expected_route_version"}` | 202 Trip, `route_version+1`, `status=replanning`, outbox StopMissed.v1 с `trigger=manual_retry` | 404; 409 версия не совпала или статус не `replan_failed`/`no_suitable_stations` |
| `GET /v1/trips/{id}` | внешний, владелец | — | 200 Trip | 404 нет или чужой |

**`PUT /selected-stop` по статусам:**
- `awaiting_selection` и `active` — без `plan_id`, станция из текущего плана, `route_version` не меняется.
- `off_route` — **обязателен новый `plan_id`**. Клиент получает его синхронным `POST /v1/plans` от текущей позиции до прежнего финиша. Trip берёт план через `GET /internal/v1/plans/{id}` с `X-On-Behalf-Of`, поднимает `route_version` на 1 и заменяет геометрию и смещения станций. `trip_id` сохраняется.
- Остальные статусы — 409.

**`POST /replan`** разрешён только из `replan_failed` и `no_suitable_stations`. Из `off_route` — 409: от старого маршрута пересчитывать нельзя, нужен путь через `PUT /selected-stop` с новым планом.

**Trip** — поля ответа:
- `trip_id`, `status`, `route_version`.
- `status` — одно из: `active` | `replanning` | `awaiting_selection` | `no_suitable_stations` | `replan_failed` | `off_route` | `completed`.
- `selected_station_id` — сбрасывается в `null` при пропуске.
- `missed_station_id`, `plan_id`, `applied_event_id` (`null`, пока не применён ни один PlanReady).
- `watch_station_id` — ближайшая впереди **станция-кандидат** (из `candidates`, не из `excluded`) последнего применённого плана.
  - Действует в `awaiting_selection`, `replanning` и `replan_failed`, в остальных статусах `null`.
  - Её пропуск по тем же условиям, что у выбранной станции, даёт `route_version+1`, `replanning` и новый StopMissed. Каждая станция срабатывает один раз.
  - `null`, если кандидатов впереди нет: тогда автоматического пересчёта нет, а в `replan_failed` остаётся `POST /replan`.
  - Полное правило — [architecture.md, раздел 5](../docs/architecture.md#5-правило-пропуска-отклонение-и-фильтр-шума), сценарий — [раздел 6](../docs/architecture.md#6-трасса-трёх-gps-точек-и-поздний-ответ-учебная).
- `position_result` и `miss_counter` — только в ответе на точку.
- `candidates` — копия из применённого плана, кандидаты с `location {lat, lon}`, `offset_along_route_m` (по геометрии текущей версии), `hours_text` и `explanation`.
- `last_position`: `lat`, `lon`, `along_m`, `cross_track_m`, `recorded_at`.
- `fuel_estimate_l` — оценка: база — топливо из запроса плана для v1, `result.fuel_l` применённого PlanReady для следующих версий, минус расход по `along_m` текущей геометрии.
- **Статус по статусу плана** — одно правило для `POST /v1/trips` и для применения PlanReady:
  - `stop_required` без выбранной станции → `awaiting_selection`, `watch_station_id` = первый кандидат;
  - `stop_required` с выбранной станцией → `active` («В пути»);
  - `reachable_without_stop` → `active` («Топлива хватает до финиша»), `watch_station_id=null`, станции по пути только для просмотра, автопересчёта нет;
  - `no_suitable_stations` → `no_suitable_stations`, доступен `POST /replan`;
  - PlanReady `failed` → `replan_failed`.
- `pending` при `replanning`: `route_version`, `since` (`pending_since`, выставляется при каждом повышении версии; сторож считает 120 с от него), `event_id` исходящего StopMissed, `behind_station_ids`.
- `last_position` после применения плана перепроецируется на его геометрию. В примерах позиция снимка — начало новой геометрии, поэтому `along_m=0`.
- `no_suitable_reason` (`code`, `message`) при `no_suitable_stations`.
- `last_error` (`code`, `message`) при `replan_failed`.
- `display.status_text` — по статусу:

| `status` | `display.status_text` |
|---|---|
| `active` | «В пути», если выбрана станция; «Топлива хватает до финиша», если план `reachable_without_stop` и станция не выбрана |
| `replanning` | «Идёт пересчёт» |
| `awaiting_selection` | «Выберите АЗС» |
| `no_suitable_stations` | «Подходящих АЗС нет» (плюс `display.reason_text`) |
| `replan_failed` | «Не удалось рассчитать маршрут» |
| `off_route` | «Вы отклонились от маршрута» |
| `completed` | «Поездка завершена» |

Переходы статусов — [architecture.md, раздел 4](../docs/architecture.md#4-статусы-поездки). Повтор `POST /positions` с тем же `seq` возвращает прежний результат и не меняет счётчик. Правила пропуска и отклонения — [architecture.md, раздел 5](../docs/architecture.md#5-правило-пропуска-отклонение-и-фильтр-шума).

Примеры: [P3](examples/trips-positions-post-p3.json), [ожидание](examples/trips-get-replanning.json), [ошибка пересчёта](examples/trips-get-replan-failed.json), [итог сценария B, v3](examples/trips-get-v3-awaiting.json), [после пересчёта](examples/trips-get-after-replan.json), [подходящих нет](examples/trips-get-no-suitable.json), [чужая поездка](examples/trips-get-foreign-404.json), [без токена](examples/trips-get-no-token-401.json), [БД недоступна](examples/trips-get-db-unavailable-503.json).

Проверки: `GET /health`, `GET /ready`.

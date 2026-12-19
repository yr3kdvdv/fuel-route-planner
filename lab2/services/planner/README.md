# planner · отбор и объяснение остановок (B5, #6)

Собирает маршрут (routing), профиль и литры (vehicle) и кандидатов коридора (catalog), проверяет дорожную достижимость, тип топлива, лимит объезда и часы работы в местном времени станции на момент прибытия. Сортирует подходящие АЗС и объясняет каждое решение. Свои данные — `planner_db` (планы). Чужие таблицы не читает: соседи доступны только по их API. Контракт — [planner.v1.json](../../contracts/openapi/planner.v1.json), правила — [rest.md](../../contracts/rest.md#planner).

## Как считается `POST /v1/plans`

| Шаг | Вызов | Таймаут |
|---|---|---|
| 1 | vehicle `POST /v1/range` (профиль или параметры, литры, владелец через `X-On-Behalf-Of`) ‖ routing `POST /internal/v1/routes` | 2 с ‖ 3 с |
| 2 | catalog `POST /internal/v1/stations/corridor`, буфер 2000 м, **без** фильтра топлива | 2 с |
| 3 | отсев по топливу, затем routing `POST /internal/v1/detours`: по 25 станций, до 4 вызовов параллельно | 3 с |
| 4 | [app/planning.py](app/planning.py): достижимость, объезд, часы, порядок, объяснения | — |
| 5 | одна запись в `planner_db`, ответ = сохранённый план | 3 с |

Бюджет 3 + 2 + 3 = 8 с, как в контракте; тест задерживает routing на 2.6 с, catalog и vehicle на 1.65 с — ответ за 6.9 с. vehicle вызывается **один раз**: весь план считается по одной версии профиля, даже если его правят во время расчёта. Сервисный токен `svc:planner` берётся у компонента доступа и кешируется; на 401 от соседа — один повтор со свежим токеном.

## Правила (все сравнения без округления)

- Топливо: тип водителя ∈ `fuel_types`, иначе `fuel_type_mismatch` (до routing).
- Достижимость по дороге: `distance_to_station_m × расход ≤ (топливо − резерв) × 100 000`, иначе `below_reserve_at_arrival`. Станция без дорожного проезда (routing `no_route`) — тоже `below_reserve_at_arrival` с объяснением «недостижима по дорогам».
- Объезд: `detour_s ≤ max_detour_min × 60`, иначе `detour_exceeds_limit`.
- Часы: момент прибытия = `departure_at + duration_to_station_s`, переводится в IANA-зону станции. `closed` исключает, `unknown` допускает с `hours_unknown` и словами «график неизвестен». Разбирается строгое подмножество OSM `opening_hours` ([app/hours.py](app/hours.py)), всё прочее (PH, месяцы, sunrise, `+`) — `unknown`.
- Порядок: `detour_s` ↑, `distance_to_station_m` ↑, `station_id` ↑. Повтор запроса даёт тот же порядок.
- `after_refuel_reaches_destination`: `(бак − резерв) × 100 000 ≥ (distance_via − distance_to) × расход`.

## Точность

- **Ручные параметры** (`vehicle`): planner считает сам по формуле vehicle на числах, введённых водителем, — `Fraction` из десятичного текста JSON, а не double, который vehicle возвращает в ответе. 19 л, расход 7.0000000000000001, 200 000 м: остаток 4.9999999999999998 < 5 → станция исключена. Тест сверяет литры с `vehicle /v1/range` на те же расстояния.
- **Профиль** (`vehicle_id`): planner считает по баку и расходу из того единственного ответа vehicle, как vehicle их публикует (JSON double). Профиль, сохранённый с точностью выше double (7.0000000000000001), планируется как 7.0 — так его видит и сам водитель в `GET /v1/vehicles/{id}`. Решение ведущего после ревью Codex f4f49a9: одна версия профиля и бюджет 8 с важнее 17-й значащей цифры; точный вывод чисел из vehicle — возможное изменение B3.
- **Числа во входе**: то же правило, что у vehicle, — 0 или 1e-30 ≤ |x| < 1e31, не больше 34 значащих цифр; иначе 400 до вызова соседей.
- **Время**: смещение UTC строго 00–23 ч, 00–59 мин (`+02:60` → 422); выезд, после которого прибытие выходит за календарь (`9999-12-31T23:59Z`), → 422.
- **Объяснение** исключения по резерву сравнивает литры точно («останется 4.9999999 л, это меньше резерва 5 л»), без округлённого сравнения метров.
- **Показ** огромных величин (расход 1e-30 → запас 2·10³³ км) форматируется целочисленно, без ограничения 28 цифр Decimal.

## Три разных ответа

| Ситуация | Ответ |
|---|---|
| Подходящих АЗС нет, всё проверено | 200 `status=no_suitable_stations`, `reason.code` |
| Часть станций не проверена, кандидат есть | 200 `completeness=partial`, `unchecked_station_ids` |
| Часть не проверена, кандидатов нет | 504 `partial_dependency_timeout` / 502 `partial_dependency_failure` |
| routing, catalog или vehicle не ответил / ответил ошибкой | 504 `<dep>_timeout` / 502 `<dep>_error` |
| Нет дороги между точками | 422 `no_route` |
| Неверный ввод топлива (больше бака) | 422 от vehicle как есть |
| Своя БД недоступна | 503 `database_unavailable`, `/ready` 503 |
| Компонент доступа не выдал токен | 503 `not_ready` |

## Конфигурация (только окружение)

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `SERVICE_NAME`, `PORT` | `planner`, `8005` (в образе) | имя в логах и порт |
| `DATABASE_URL` | обязательна | `planner_svc` → `planner_db` |
| `JWKS_URL`, `JWT_ISSUER` | обязательны | проверка JWT |
| `ON_BEHALF_ALLOWED_CALLERS` | пусто | `svc:trip` — для `GET /internal/v1/plans/{id}` |
| `ROUTING_URL`, `CATALOG_URL`, `VEHICLE_URL` | обязательны | адреса соседей |
| `AUTH_TOKEN_URL` | обязательна | `http://auth:8000/internal/v1/auth/service-token` |
| `PLANNER_CLIENT_ID`, `PLANNER_CLIENT_SECRET` | `svc:planner`, обязателен | сервисный клиент (секрет только из окружения) |
| `ROUTING_TIMEOUT_S`, `CATALOG_TIMEOUT_S`, `VEHICLE_TIMEOUT_S`, `AUTH_TIMEOUT_S` | `3`, `2`, `2`, `2` | пределы вызовов |
| `PLANNER_TIMEZONE` | `Europe/Bucharest` | зона плана (`created_at`, `timezone`) |
| `CORRIDOR_LIMIT`, `DETOUR_BATCH_SIZE`, `DETOUR_MAX_BATCHES` | `200`, `25`, `4` | лимиты коридора и одной волны объездов |

Без обязательной переменной процесс не стартует и называет её, значение не печатает.

## Запуск и проверки

```sh
make test          # planner-test: живые planner, catalog, vehicle, routing, одноразовая БД
make contracts     # K4.planner: OpenAPI кода = контракт
sh lab2/tests/planner/e2e.sh   # шесть отдельных контейнеров, настоящий auth, остановка routing
```

Отдельный запуск образа: `docker build -f lab2/services/planner/Dockerfile -t frp/planner:dev lab2`, затем `docker run` с переменными из таблицы (пример — [e2e.sh](../../tests/planner/e2e.sh)). Миграции: `python -m frp_platform.migrate migrations`.

С B8 (#9) planner входит в `lab2/compose.yaml` (`planner-migrate` + `planner`, порт 8005 только во внутренней сети) и в шлюз: `POST /v1/plans`, `GET /v1/plans/{id}`. routing в compose работает на фиксированном демо-графе, реальный OSRM подключается `make demo-osrm`. Сквозные проверки — `e2e.sh`, `make e2e`, `make demo`.

## Пересчёт после пропуска (B6, #7)

Вход — StopMissed.v1 из очереди `planner.stop_missed.v1`, выход — PlanReady.v1 через `outbox` и ретранслятор. Код — [app/replan.py](app/replan.py). Расчёт тот же, что у `POST /v1/plans` (`compute()`): старт — позиция снимка, `departure_at` — её `recorded_at`, ручные параметры из `constraints`, топливо снимка. Вызов vehicle идёт с `X-On-Behalf-Of = owner_sub`, станции из `behind_station_ids` исключаются по id с `behind_position`, без запроса к routing.

| Шаг | Что делает planner | Таблицы `planner_db` |
|---|---|---|
| tx1 | `INSERT … ON CONFLICT (trip_id, route_version, event_type) DO UPDATE attempt+1, lease_until=now()+15 с` — только при `processing`, истёкшей аренде и `attempt < 3` | `plan_requests` |
| ключ уже конечный | расчёта нет, `published_at = NULL` у сохранённого PlanReady: уходит **тот же** `event_id`, ACK | `outbox` |
| аренда свежая | копия в `.retry` через 5 с, попытка не считается | — |
| tx2 | ограждение `WHERE status='processing' AND attempt=$мой`, затем план и PlanReady.v1 в одной транзакции, ACK после COMMIT | `plan_requests`, `plans`, `outbox` |
| ошибка зависимости | попытка 1 и 2: освободить аренду, копия в `.retry` через 5 с и 30 с; попытка 3 или `no_route`: `failed` + PlanReady `failed` | `plan_requests`, `outbox` |
| `planner_db` недоступна | копия в `.retry` через 30 с без счёта попыток | — |
| неразбираемое или другая версия | `reject` → `planner.stop_missed.v1.dlq` | — |

`prefetch=1`: сообщения обрабатываются по одному, остальные видны в очереди. Архитектура предлагала 4, но поток потребителя всё равно один.

Повтор вычисления допустим (`attempt` 2 после падения во время расчёта), второго результата для ключа нет: `outbox` UNIQUE `(trip_id, route_version)`. Точка сбоя только для теста: `PLANNER_FAULT=crash_after_commit` — процесс выходит с кодом 70 сразу после COMMIT tx2, до ACK (`make e2e`).

| Переменная | По умолчанию |
|---|---|
| `RABBITMQ_URL` | обязательна (пароль не логируется); без брокера синхронный `POST /v1/plans` работает, `/ready` показывает `checks.broker = "down"` |
| `PLANNER_LEASE_S` | 15 |
| `PLANNER_RETRY_DELAYS_S` | `5,30` (в e2e `1,2`) |
| `PLANNER_BUSY_RETRY_S`, `PLANNER_DB_RETRY_S` | 5, 30 |
| `PLANNER_FAULT` | пусто; `crash_after_commit` только в тестовом прогоне |

Отличие от схемы PlanReady.v1: первая точка `geometry_polyline` — позиция снимка, привязанная routing к дороге (узел графа, точка OSRM), а не сырые GPS-координаты. Разница не больше `ROUTING_MAX_SNAP_M`; trip всё равно перепроецирует позицию на новую геометрию. Смещения станций посчитаны catalog по этой же геометрии, поэтому они с ней согласованы.

## Логи

JSON: `timestamp`, `service`, `level`, `request_id`, `message`; пересчёт — `replan_started`, `replan_stored`, `replan_duplicate`, `lease_busy`, `lost_lease`, `replan_attempt_failed`, `replan_failed`, `event_published` с `trip_id`, `event_id`, `route_version` и `request_id` исходной точки; итог `plan_created plan_id=… status=… candidates=… excluded=… unchecked=…`, отказы `routing_error`, `catalog_timeout`, `partial_dependency_timeout` с `reason`, `owner_mismatch`. Координаты водителя и токены в лог не пишутся.

## Ограничения

- Одна остановка. Цепочки остановок и GPS — вне B5. Пересчёт по StopMissed.v1 и исходящее PlanReady.v1 — раздел B6 выше.
- Больше 100 станций с нужным топливом в коридоре не проверяются в одной волне (4 × 25): лишние попадают в `unchecked_station_ids` (честный `partial`). Причина называется прямо — «превышен лимит расчёта planner… повтор не поможет», а не отказ routing. Без кандидатов статус по контракту 502 `partial_dependency_failure` (или 504, если среди причин есть таймаут routing), но `detail` говорит о лимите.
- Профиль (`vehicle_id`) планируется с точностью double, как его публикует vehicle. Пример расхождения: 33 л, резерв 5 л, расход профиля 7.0000000000000001, 400 км — planner по профилю `reachable_without_stop` (7.0 → 5 л на финише), а `vehicle /v1/range` по тому же профилю `reachable: false`; ручной ввод тех же чисел → `stop_required`. Решение ведущего (ревью f4f49a9).
- catalog не сообщает об обрезке коридора на лимите 200: planner пишет в лог `corridor_at_limit`.

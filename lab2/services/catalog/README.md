# catalog · каталог АЗС и геопоиск (B2, #3)

Хранит станции в PostGIS и ищет **кандидатов**: в видимой области карты (bbox), в радиусе точки и в коридоре вдоль маршрута. Фильтрует по сети (`brand`) и топливу (`fuel_type`). Все расстояния считаются по прямой на эллипсоиде WGS 84. Дорожную достижимость и время объезда каталог не определяет: это работа routing и planner.

Контракт — [`contracts/openapi/catalog.v1.json`](../../contracts/openapi/catalog.v1.json), резюме — [`contracts/rest.md`](../../contracts/rest.md#catalog). Сервис собран на шаблоне B1, см. [`services/README.md`](../README.md).

## Координаты и единицы

| Где | Порядок и единицы |
|---|---|
| Объект станции, точка радиуса | `{"lat": 47.1585, "lon": 27.6014}` и `lat=…&lon=…`, градусы WGS 84 |
| `bbox` | `min_lon,min_lat,max_lon,max_lat`, **долгота первой**, не больше 2°×2° (сравнение в десятичной арифметике, ровно 2° допустимо), края включены |
| GeoJSON-линия коридора | `[[lon, lat], …]`, **долгота первой** |
| `radius_m`, `buffer_m`, `distance_m`, `distance_from_line_m`, `offset_along_route_m` | метры, без округления |

Если перепутать порядок (`lat,lon` вместо `lon,lat`), запрос останется допустимым, но укажет на другую точку Земли. Ответ будет пустым, а не ошибкой (тесты B8 и C6).

## API

| Операция | Кто | Суть |
|---|---|---|
| `GET /v1/stations?bbox=…` или `?lat=&lon=&radius_m=` | водитель через шлюз | ровно один режим; `fuel_type`, `brand` (1–100 символов, без учёта регистра), `limit` ≤ 500, по умолчанию 100; `truncated: true`, если станций больше `limit` |
| `GET /v1/stations/{station_id}` | водитель через шлюз | `st-node-42`, `st-way-42`; нет станции → 404 `station_not_found` |
| `POST /internal/v1/stations/corridor` | сервисный токен (planner) | станции с `distance_from_line_m ≤ buffer_m`, по возрастанию `offset_along_route_m` от первой точки линии |
| `POST /internal/v1/stations/batch` | только `CATALOG_BATCH_CALLERS` (import) | upsert и удаление по ключу `(osm_type, osm_id)`, одна транзакция, до 1000 элементов в каждом списке |
| `GET /health`, `GET /ready`, `GET /openapi.json` | внутренняя сеть | `/ready` = 503, если `catalog_db` не ответила за 2 с |

Порядок выдачи стабилен: bbox — по `station_id`, радиус — по `distance_m`, коридор — по `offset_along_route_m`. При равенстве дальше сортируется по `station_id`. Граница включена: станция с `distance_m = radius_m` попадает в ответ, решение принимается по тому же числу, что получает клиент.

**Обновление станции.** Ключ источника — пара `(osm_type, osm_id)`, поэтому `node/42` и `way/42` — разные станции. `station_id` выводится из ключа, и повторная поставка сохраняет его. Если поля не изменились, запись не трогается (`unchanged`). Порядок и повторы в `fuel_types` изменением не считаются. Удаление отсутствующей станции не ошибка: `deleted=0`.

**Ошибки.** 400 — синтаксис: не число, `bbox` не из четырёх чисел, неизвестный параметр или поле, строка вместо числа. 422 — значение: широта вне ±90, перевёрнутый или слишком большой bbox, оба режима сразу, линия нулевой длины, неизвестная IANA-зона, дубль ключа в пачке. 401 — нет токена, неверный или просроченный токен, пользовательский токен на `/internal/*`. 403 `forbidden_role` — сервис не из `CATALOG_BATCH_CALLERS`. 503 `database_unavailable` и `Retry-After: 5`. Тело — `application/problem+json` с `request_id`, без SQL и адресов.

**Логи.** JSON-строка с `timestamp`, `service`, `level`, `request_id`, `message`. Query string в лог не пишется: координаты водителя — личные данные.

## Конфигурация (только окружение)

| Переменная | Пример | Обязательна |
|---|---|---|
| `SERVICE_NAME` | `catalog` | да |
| `DATABASE_URL` | `postgresql://catalog_svc:<пароль>@postgres:5432/catalog_db` | да |
| `JWKS_URL`, `JWT_ISSUER` | `http://auth:8000/.well-known/jwks.json`, `frp-auth` | да |
| `CATALOG_BATCH_CALLERS` | `svc:import` | да |
| `PORT`, `JWT_USER_AUDIENCE`, `JWT_INTERNAL_AUDIENCE` | `8002`, `frp-api`, `frp-internal` | нет |
| `DB_POOL_MAX`, `DB_TIMEOUT_S`, `DB_QUERY_TIMEOUT_S`, `LOG_LEVEL` | `5`, `2`, `3`, `INFO` | нет |

Если обязательной переменной нет, процесс падает при старте и называет её, значение не печатается. Пароль берётся из `lab2/.env` (`make env`), в git его нет.

## Запуск и проверки

```sh
make test        # unit платформы + 109 тестов каталога на живом процессе с одноразовой PostGIS
make contracts   # OpenAPI, схемы событий, встроенные примеры, OpenAPI кода = контракт, данные = контракт
make up && make smoke   # вся платформа через шлюз, раздел CT1–CT18

# только каталог и его зависимости
docker compose -f lab2/compose.yaml --env-file lab2/.env -p frp up -d --build --wait postgres auth catalog
```

`make test` поднимает свою PostgreSQL в tmpfs на отдельной Docker-сети и не трогает данные `make up`. Тестовый набор — [`tests/data/catalog-stations.json`](../../tests/data/catalog-stations.json): 10 вымышленных станций с известными координатами. Ожидаемые ответы — [`tests/data/catalog-cases.json`](../../tests/data/catalog-cases.json).

## Пример для водителя

Водитель в центре Ясс (47.1585 N, 27.6014 E) ищет АЗС в радиусе 1 км:

```
GET /v1/stations?lat=47.1585&lon=27.6014&radius_m=1000      (через шлюз, Bearer-токен водителя)
200 {"stations": [st-node-1004 485 м, st-node-1001 500 м, st-node-1002 910 м], "truncated": false}
```

Станция `st-node-1003` в 1501 м в ответ не попадает. С `fuel_type=lpg` и радиусом 2 км остаётся только она.

## Ограничения

- Только кандидаты по прямой. Станция в 150 м от трассы может требовать 13 минут объезда: это решают routing и planner.
- `offset_along_route_m` — длина линии на эллипсоиде до ближайшей к станции точки, ближайшая точка тоже ищется на эллипсоиде (функции geography PostGIS ≥ 3.4). Проекция в градусах ошибалась на диагональных участках: 651,80 м вместо 354,84 м. На петлях маршрута выбирается ближайший участок.
- Коридор режется по `limit` (до 200) в порядке маршрута. Поля `truncated` в контракте коридора нет.
- Антимеридиан и полюса не поддерживаются: bbox с `min_lon > max_lon` отклоняется.
- Станции попадают в каталог только через `batch`; пишет его сервис импорта OSM, см. [`services/import`](../import/README.md) (#3, часть 2).

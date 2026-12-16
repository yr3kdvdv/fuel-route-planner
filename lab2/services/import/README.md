# import · импорт АЗС из OpenStreetMap (B2, #3, часть 2)

Отдельный процесс со своей БД `import_db`. Скачивает региональную выгрузку Geofabrik `.osm.pbf`, берёт объекты `amenity=fuel`, нормализует их и передаёт каталогу **только через его внутренний API** `POST /internal/v1/stations/batch` с сервисным токеном `svc:import`. Таблиц каталога import не читает и не пишет.

Контракт — [`contracts/openapi/import.v1.json`](../../contracts/openapi/import.v1.json), резюме — [`contracts/rest.md`](../../contracts/rest.md#import). Сервис собран на шаблоне B1, см. [`services/README.md`](../README.md).

## API

| Операция | Кто | Суть |
|---|---|---|
| `POST /v1/imports` `{"region": "romania", "source": "geofabrik"}` | роль `admin` через шлюз | 202 задание `queued`. Без `source_url` — адрес по умолчанию; `"source_url": null` — 400 `bad_request`, `""` — 422 `validation_failed`, задание не создаётся. 409 `import_in_progress`, если задание региона уже `queued` или `running`. 422 `validation_failed`: регион не настроен (`unknown_region`) или `source_url` вне источника (`source_not_allowed`) |
| `GET /v1/imports/{import_id}` | роль `admin` через шлюз | статус, статистика, происхождение данных; нет задания или id не UUID → 404 `import_not_found` |
| `GET /health`, `GET /ready`, `GET /openapi.json` | внутренняя сеть | `/ready` зависит **только** от `import_db`: отказ каталога — состояние задания, а не неготовность сервиса |

Без токена 401, токен водителя 403 `forbidden_role`, сервисный токен на `/v1` 401. Ошибки — `application/problem+json` с `request_id`, без SQL, адресов и stack trace.

## Задание и статусы

```
queued → running ─┬→ succeeded         каталог ответил 200 на каждую пачку этой попытки
                  ├→ delivery_failed   разобрано и сохранено в import_db, каталог не принял все пачки;
                  │                    повтор сам через 5, 10, 20 … 300 с, до 8 попыток
                  └→ failed            выгрузка не скачана или не разобрана (каталог не тронут)
```

| Поле ответа | Что значит |
|---|---|
| `stats.seen` | объектов `amenity=fuel` в файле |
| `stats.created / updated / unchanged` | сравнение с прошлым состоянием региона в `import_db` по хешу нормализованной станции |
| `stats.deleted` | станции региона, пропавшие из выгрузки: уходят в каталог как удаления |
| `stats.invalid` | отклонены: нет ни топлива, ни известной сети (`no_fuel_types`), только неподдерживаемое топливо (`unsupported_fuel_types`), relation (`relation_unsupported`) |
| `stats.fuel_inferred` | приняты без единого `fuel:*=yes`: бензин и/или дизель выведены по известной сети, явное `=no` не переопределяется |
| `stats.delivered` | передано каталогу в последней попытке |
| `source_checksum` | SHA-256 скачанного файла |
| `dataset` | источник, адрес после перенаправлений, версия, дата данных, лицензия `ODbL-1.0`, атрибуция «© OpenStreetMap contributors», размер, `test_data` |
| `last_error` | код и текст без адресов: `catalog_error`, `catalog_timeout`, `catalog_rejected`, `catalog_forbidden`, `auth_unavailable`, `download_failed`, `source_invalid`, `source_not_allowed`, `superseded` … |

**Почему повтор безопасен.** Каждая поставка отправляет все живые станции региона из `import_db` и ещё не подтверждённые удаления. Каталог делает upsert по ключу `(osm_type, osm_id)`, поэтому пачка, пришедшая дважды, даёт `unchanged`, а не дубль. Повтору не нужны ни файл, ни новая загрузка. `succeeded` пишется условным `UPDATE … WHERE status='running'` и только после ответа 200 на все пачки. Процесс, убитый посреди поставки, оставляет задание `running` с истекающей арендой (`lease_until`, 60 с), и следующий запуск продолжает его со своей стадии.

## Нормализация (app/osm.py)

| Поле каталога | Правило |
|---|---|
| ключ | `(osm_type, osm_id)`: node/42 и way/42 — разные станции (`st-node-42`, `st-way-42`) |
| `location` | node: координаты; way: среднее различных узлов контура; WGS 84, 7 знаков |
| `name` | `name` → `brand` → «АЗС» |
| `brand` | тег `brand` без лишних пробелов или `null`; `operator` сетью не считается |
| `fuel_types` | `fuel:*=yes` → `petrol` (octane_80…102, e5, e10), `diesel` (diesel, HGV_diesel, GTL_diesel), `lpg`, `cng`; без повторов, по алфавиту. Нет ни одного `fuel:*=yes` и сеть известна (Petrom, OMV, Rompetrol, Lukoil, MOL, SOCAR, Gazprom, Oscar, Shell, Aral, Eni) → `["diesel", "petrol"]` и `fuel_inferred`, **кроме явно запрещённого источником**: `fuel:diesel=no` убирает дизель, `fuel:octane_95=no` убирает бензин, оба → `no_fuel_types`. `fuel:HGV_diesel=no` (нет колонки для грузовиков) дизель для легковых не запрещает. Есть `fuel:*=yes`, но все неподдерживаемые (`e85`, `electricity`, `octane`) → `unsupported_fuel_types`, без предположения |
| `opening_hours` | строка OSM без лишних пробелов или `null` («график неизвестен») |
| `timezone` | IANA-зона региона из `IMPORT_REGIONS` |

Файл читается двумя проходами (libosmium): сначала только `amenity=fuel`, затем координаты узлов контуров. На `romania-261214` (335 МБ, 41,9 млн узлов, 1 CPU): 37 с, пик памяти 62 МБ.

## Конфигурация (только окружение)

| Переменная | Пример | Обязательна |
|---|---|---|
| `SERVICE_NAME`, `DATABASE_URL` | `import`, `postgresql://import_svc:<пароль>@postgres:5432/import_db` | да |
| `JWKS_URL`, `JWT_ISSUER` | `http://auth:8000/.well-known/jwks.json`, `frp-auth` | да |
| `CATALOG_URL` | `http://catalog:8002` | да |
| `AUTH_TOKEN_URL` | `http://auth:8000/internal/v1/auth/service-token` | да |
| `IMPORT_CLIENT_SECRET` | из `lab2/.env` (`make env`) | да |
| `IMPORT_REGIONS` | `romania=Europe/Bucharest` | да |
| `IMPORT_SOURCE_BASE` | `https://download.geofabrik.de/europe/`: любой адрес загрузки и перенаправления должен начинаться с него | да |
| `IMPORT_CLIENT_ID`, `PORT` | `svc:import`, `8001` | нет |
| `IMPORT_BATCH_SIZE` | `500` (1…1000, лимит каталога) | нет |
| `IMPORT_CATALOG_TIMEOUT_S`, `IMPORT_DOWNLOAD_TIMEOUT_S`, `IMPORT_MAX_DOWNLOAD_MB` | `5`, `60`, `1024` | нет |
| `IMPORT_RETRY_BASE_S`, `IMPORT_RETRY_MAX_S`, `IMPORT_MAX_DELIVERY_ATTEMPTS` | `5`, `300`, `8` | нет |
| `IMPORT_LEASE_S`, `IMPORT_POLL_S`, `IMPORT_WORK_DIR` | `60`, `1`, `/tmp/import` | нет |

Если обязательной переменной нет, процесс падает при старте и называет её, значение не печатается. Контейнер импорта получает только свой секрет: `svc:import` добавляется в `AUTH_SERVICE_CLIENTS` компонента доступа через compose.

## Запуск и проверки

```sh
make test        # unit + catalog + 42 теста import на живых процессах (import, catalog, PostGIS)
make contracts   # K4.import: OpenAPI кода = контракт; K6: выборка import принимается batch
make up && make smoke   # раздел IM1–IM13 через шлюз

# только import и его зависимости (каталог не обязателен: без него задание будет delivery_failed)
docker compose -f lab2/compose.yaml --env-file lab2/.env -p frp up -d --build --wait postgres auth import
```

Тестовая выборка — [`tests/data/import-sample.osm`](../../tests/data/import-sample.osm), **вымышленные данные** около Ясс (регион `test-iasi`, в ответе `dataset.test_data = true`), ожидаемый результат — [`tests/data/import-expected.json`](../../tests/data/import-expected.json). Настоящая выгрузка в git не попадает (`*.osm.pbf` в `.gitignore`), её скачивает сам сервис.

## Пример для оператора

```
POST /v1/imports {"region": "romania", "source": "geofabrik"}   (токен ops_admin)
202 {"import_id": "…", "status": "queued", "dataset": null, …}
GET /v1/imports/{import_id}
200 {"status": "succeeded", "stats": {"seen": 3025, "created": 2072, "invalid": 953,
     "fuel_inferred": 1427, …}, "dataset": {"version": "seq 4998", "license": "ODbL-1.0", …}}
```

## Ограничения

- Relation-АЗС (4 в Румынии) отклоняются; координата way — среднее узлов, а не центр площади.
- `fuel_inferred` — допущение: каталог не хранит признак «топливо выведено». Планировщик (B5) увидит такие АЗС как обычные бензин/дизель.
- Один обработчик на процесс; одновременно не больше одного активного задания на регион (уникальный индекс). Для ЛР3 import — один экземпляр (Job).
- Объект, попавший в две пересекающиеся выгрузки, принадлежит региону последнего импорта.
- Сломанная, но читаемая выгрузка с малым числом АЗС удалит остальные станции региона: порога «слишком много удалений» нет.

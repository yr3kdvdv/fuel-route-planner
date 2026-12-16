# vehicle · профиль машины и запас хода (B3, #4)

Водитель выбирает модификацию по марке, модели и году, затем двигатель из ответа. Можно поправить паспортные данные или ввести машину, которой нет в справочнике. Сервис считает запас хода и остаток топлива у каждой АЗС.

Контракт: [`contracts/openapi/vehicle.v1.json`](../../contracts/openapi/vehicle.v1.json), правила — [`contracts/rest.md`](../../contracts/rest.md#vehicle). Порт 8004 только во внутренней сети. Снаружи доступ идёт через шлюз `:8080/v1/…`.

## API

| Операция | Кто | Что делает |
|---|---|---|
| `GET /v1/vehicle-models?make=&model=&year=` | пользователь | Ищет модификации без учёта регистра. Каждая запись — один двигатель с `fuel_type`, `tank_l` и `consumption_l_per_100km`. Неизвестный или повторённый параметр и нецелый `year` дают 400, `year` вне 1950–2100 даёт 422. |
| `POST /v1/vehicles` | пользователь | Принимает `{"model_id"}` (можно с исправленными полями) или ручной ввод `{"fuel_type","tank_l","consumption_l_per_100km"}`. Возвращает `source`: `catalog`, `catalog_edited` или `manual`. |
| `GET` / `PATCH /v1/vehicles/{id}` | владелец | Возвращает или исправляет профиль. Чужой профиль даёт тот же 404 `vehicle_not_found`, что и несуществующий. |
| `POST /v1/range` | пользователь или `svc:planner` + `X-On-Behalf-Of` | Считает запас хода и `arrivals[]` с полями `fuel_at_arrival_l` и `reachable`. |
| `GET /health`, `GET /ready`, `/openapi.json` | внутренняя сеть | `/ready` отвечает 503, если `vehicle_db` недоступна. |

Формулы сервис считает в точных дробях (`Fraction`) и округляет только поле `display.range`:

```
range_m           = max(0, fuel_l − reserve_l) × 100 000 / consumption_l_per_100km
fuel_at_arrival_l = fuel_l − distance_m × consumption_l_per_100km / 100 000
reachable         = fuel_at_arrival_l ≥ reserve_l
```

Остаток топлива можно указать одним из трёх способов: `{"fuel_l"}`, `{"fuel_pct"}` или `{"full_tank": true}`. Сервис отвечает 422 `validation_failed` в таких случаях:

- расход ≤ 0;
- отрицательное топливо или резерв;
- литров больше объёма бака (`exceeds_tank`);
- больше 100 %;
- два способа ввода сразу (`fuel_input_conflict`);
- одновременно `vehicle_id` и параметры машины (`vehicle_input_conflict`).

Строка вместо числа, неизвестное поле, `full_tank` не равный JSON `true` (например `1`) и UUID не в нижнем регистре с дефисами дают 400.

Числа в теле запроса читаются как `Decimal`, а не float. Поэтому 200000.00000000001 м остаётся больше 200 000 м и при 19 л считается недостижимым. Ограничение: число длиннее 40 символов или с порядком вне 1e±30 отклоняется с 400 ещё до расчёта. В ответе числа — обычные JSON-числа (float), но решение `reachable` уже принято точно.

## Пример для водителя

Бак 50 л, половина бака, резерв 5 л, расход 7 л/100 км. АЗС стоят на 200 и 285,8 км.

```sh
curl -s localhost:8080/v1/range -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"fuel_type":"petrol","tank_l":50,"consumption_l_per_100km":7,"reserve_l":5,
       "fuel":{"fuel_pct":50},"distances_m":[200000,285800]}'
# range_m 285714.28571428574, display "≈286 км";
# 200 км: останется 11.0 л, reachable true; 285,8 км: 4.994 л < 5, reachable false
```

## Запуск и конфигурация

Сервис запускается отдельно, только со своей БД и `auth`:

```sh
make env && docker compose -f lab2/compose.yaml --env-file lab2/.env -p frp up -d --build --wait postgres auth vehicle
```

Переменные окружения:

- обязательные: `SERVICE_NAME`, `DATABASE_URL`, `JWKS_URL`, `JWT_ISSUER`;
- необязательные: `ON_BEHALF_ALLOWED_CALLERS` (в compose — `svc:planner`), `DB_TIMEOUT_S`, `DB_QUERY_TIMEOUT_S`, `LOG_LEVEL`.

Если обязательной переменной нет, сервис не стартует и называет её имя, значение не печатает. Секреты лежат только в `lab2/.env`, этот файл git игнорирует.

Справочник создаёт миграция `0002_vehicle_models.sql`: 11 модификаций, 55 строк по годам. `model_id = md5(марка|модель|год|двигатель)`, поэтому на любой чистой установке он одинаковый. Цифры учебные и приблизительные (комбинированный цикл): водитель проверяет их и при необходимости правит.

## Проверка

`make vehicle-test` (входит в `make test`) поднимает настоящие процессы uvicorn и PostgreSQL в tmpfs и проверяет:

- шесть эталонов `lab2/tests/range-cases.json` реальными HTTP-запросами в трёх режимах;
- границы и отказы ввода;
- справочник, ручной ввод и исправление;
- сохранность после рестарта процесса;
- чужого пользователя и правила вызова от planner;
- 401 без токена;
- `/health` и `/ready`;
- логи с `request_id`;
- остановленную и замороженную БД (503 быстрее 4 с).

`make contracts` (K4.vehicle) сверяет OpenAPI кода с контрактом, включая ограничения. `make smoke` (O1, D1–D6) проверяет работу через настоящий шлюз.

# routing · дороги и объезды (B4, #5)

Считает по дорожной сети базовый маршрут и, для каждой АЗС, маршрут через неё от той же текущей позиции до того же финиша. Своей БД нет: граф живёт в движке. Контракт — [routing.v1.json](../../contracts/openapi/routing.v1.json), резюме — [rest.md](../../contracts/rest.md#routing). Решение «подходит ли объезд» принимает planner (B5): `detour_s ≤ max_detour_min × 60`.

## Один контракт, два адаптера

| | `ROUTING_ENGINE=fixture` | `ROUTING_ENGINE=osrm` |
|---|---|---|
| Данные | `fixtures/demo-graph.json`: синтетический граф, длины и время рёбер заданы вручную | граф OSRM региона, готовится вне Git: [docs/routing-graph.md](../../docs/routing-graph.md) |
| Сеть | не нужна | HTTP к `OSRM_URL`, `GET /route/v1/{profile}/{lon,lat;…}` |
| Где | `make test`, compose по умолчанию (`make up`, `make demo`): граф учебной дороги из `lab2/tests/e2e/data/make_graph.py` | `make demo-osrm` (compose + `lab2/tests/demo/compose-osrm.yaml`), `make routing-osrm` |
| Отказы | `no_route` (точка дальше `ROUTING_MAX_SNAP_M` от узла или нет пути) | `no_route`, `osrm_error`, `osrm_timeout` |

Оба реализуют `Engine.route(points) → Route(distance_m, duration_s, legs, geometry)` в [app/engine.py](app/engine.py). Маршрут через АЗС — один вызов с точками старт; АЗС; финиш. `legs[0]` — участок до АЗС, итог — весь путь через неё.

## Единицы

API отдаёт метры и секунды так, как их дал движок, без округления. Минуты и километры — только для людей: `мин = с / 60`, `км = м / 1000`. `detour_s = duration_via_station_s − base.duration_s` считается по десятичной записи чисел OSRM, поэтому 11580.3 − 10800.1 = 780.2, а не 780.1999999999989 ([app/units.py](app/units.py)).

Пример контракта на фиксированных данных: база 10 800 с = 180 мин, через АЗС 11 580 с = 193 мин, объезд 780 с = 13 мин; до АЗС 130 000 м и 6 120 с. При лимите 10 мин (600 с) planner исключит станцию, при 13 мин (780 с) оставит.

## Ошибки

| Ситуация | `/routes` | `/detours` |
|---|---|---|
| Нет пути или точка вне графа | 404 `no_route` | базовый путь: 422 `no_route`; одна АЗС: 200, `status: "no_route"` без чисел |
| OSRM недоступен или ответ не разобран (в т. ч. `code=Ok`, но участков не столько, сколько пар точек, число не JSON-число или < 0, пустая линия) | 502 `osrm_error` | базовый путь: 502; одна АЗС: `status: "error"` |
| OSRM не ответил за `OSRM_TIMEOUT_S` | 504 `osrm_timeout` | базовый путь: 504; одна АЗС: `status: "timeout"` |
| Неверный JSON, тип, лишнее поле | 400 | 400 |
| Координаты вне диапазона, 0 или > 25 АЗС, повтор `station_id` | 422 `validation_failed` | 422 `validation_failed` |
| Нет сервисного токена, токен пользователя, просрочен | 401 | 401 |

Базовый путь и все АЗС считаются параллельно, каждый вызов ограничен `OSRM_TIMEOUT_S` (2.5 с, включая соединение), поэтому весь `/detours` укладывается в 3 с бюджета planner. `/ready` = 503 `{"osrm": "down"}`, если OSRM не ответил на `GET /nearest/v1/{profile}/0,0` за 1 с или ответил не «200 `Ok`» и не «400 `NoSegment`» (например, 500 `InternalError`); после восстановления — снова 200 без перезапуска. `/health` от движка не зависит.

## Конфигурация (только окружение, секретов нет)

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `SERVICE_NAME`, `PORT` | `routing`, `8003` (в образе) | имя в логах и порт |
| `JWKS_URL`, `JWT_ISSUER` | обязательны | проверка сервисного JWT (aud `frp-internal`) |
| `ROUTING_ENGINE` | обязательна | `osrm` или `fixture` |
| `OSRM_URL` | обязательна для `osrm` | например `http://osrm:5000` |
| `OSRM_PROFILE` | `driving` | профиль в URL OSRM |
| `OSRM_TIMEOUT_S` | `2.5` | предел одного вызова OSRM |
| `ROUTING_FIXTURE_FILE` | обязательна для `fixture` | путь к JSON графа, в образе `/srv/fixtures/demo-graph.json` |
| `ROUTING_MAX_SNAP_M` | `1000` | точка дальше от дороги считается вне графа |

Без обязательной переменной процесс не стартует и называет её, значение не печатает.

## Отдельный запуск

```sh
docker build -f lab2/services/routing/Dockerfile -t frp/routing:dev lab2
# фиксированные данные, без OSRM и сети (JWKS нужен только для запросов с токеном)
docker run --rm -p 127.0.0.1:8003:8003 -e ROUTING_ENGINE=fixture \
  -e ROUTING_FIXTURE_FILE=/srv/fixtures/demo-graph.json \
  -e JWKS_URL=http://127.0.0.1:1/jwks.json -e JWT_ISSUER=frp-auth frp/routing:dev
curl -s localhost:8003/ready     # {"status":"ready","service":"routing","checks":{"fixture":"up"}}
curl -s localhost:8003/openapi.json | head -c 200
```

С настоящим OSRM, токеном и отказами движка всё это делает `OSRM_DATA_DIR=… make routing-osrm` ([lab2/tests/routing/osrm-live.sh](../../tests/routing/osrm-live.sh)).

## Проверки

- `make test` → `routing-test`: живые процессы routing на фиксированном графе, на поддельном OSRM (Ok, NoRoute, NoSegment, далёкая привязка, 500, не JSON, медленный ответ) и на закрытом порту.
- `make contracts` → K4.routing: OpenAPI кода = контракт, включая ограничения ответов, допустимость `null` и условие `status=ok` → пять чисел (`if/then`).
- `make routing-osrm`: отдельный прогон с настоящим OSRM и реальными АЗС.

## Логи

JSON: `timestamp`, `service`, `level`, `request_id`, `message` и коды `osrm_error`, `osrm_timeout`, `no_route` с `reason` (`off_graph`, `no_path`, `ConnectError`). Координаты и токены в лог не пишутся: позиция водителя — личные данные.

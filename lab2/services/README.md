# Шаблон сервиса (B1)

Шаблон — это библиотека [`lab2/platform`](../platform) (`frp_platform`) и пример её использования, [`vehicle`](vehicle). Шаблон даёт каждому сервису одинаковые части, бизнес-логику пишет сам сервис.

| Что даёт `create_app()` | Где |
|---|---|
| Конфигурация только из окружения. Если нет обязательной переменной, сервис падает при старте и называет её, значение не печатает | `config.py` |
| JSON-лог: `timestamp`, `service`, `level`, `request_id`, `message`, плюс поля из allowlist. Заголовки и тела в лог не попадают | `logs.py` |
| `X-Request-ID`: берётся UUID клиента или шлюза, иначе создаётся новый. Возвращается в каждом ответе | `app.py` |
| Ошибки `application/problem+json` с кодами контракта. 400 — синтаксис, неизвестное поле, `owner_id`. 422 — значения. Stack trace остаётся только в логе | `errors.py`, `app.py` |
| Проверка JWT (RS256, `iss`, `aud`, `exp`) по JWKS компонента доступа и `X-On-Behalf-Of` с allowlist `ON_BEHALF_ALLOWED_CALLERS` | `auth.py` |
| `GET /health`: процесс жив. `GET /ready`: своя БД отвечает за 2 с, иначе 503 `not_ready`. `optional_ready_checks` (B6, брокер planner и trip) видны в `checks`, но готовность не снимают | `app.py` |
| RabbitMQ для асинхронного пути (B6): топология `frp.events` / `.retry` / `.dlq`, публикация с подтверждением брокера и `mandatory`, потребитель с ручным ACK, ретранслятор `outbox`. `pika` ставят только planner и trip | `bus.py` |
| Пул БД (не больше 5 соединений) стартует без БД и сам восстанавливается. Все запросы идут через `db.run(lambda conn: ...)` с пределом `DB_QUERY_TIMEOUT_S`: сбой или «замёрзшая» БД дают 503 `database_unavailable`, брошенная запись откатывается | `db.py` |
| `json_number(gt=0, le=500)`: только JSON-число (строка `"50"` и `true` дают 400), в OpenAPI — `{"type": "number", "exclusiveMinimum": 0, "maximum": 500}` как в контракте | `types.py` |
| `problem_responses(401, 404, ...)` и схема `userBearer`: OpenAPI операции совпадает с контрактом по кодам и `security`, все ошибки — `application/problem+json`. Схема Problem, коды по статусу, Health и Ready — копии `common.v1.json`, `make unit` их сверяет | `errors.py`, `auth.py`, `app.py` |
| Миграции `python -m frp_platform.migrate migrations`: свои SQL-файлы, advisory lock, контроль изменения применённых файлов | `migrate.py` |
| OpenAPI сервиса: `/openapi.json` и `/docs` во внутренней сети. Источник истины — `lab2/contracts/openapi/<service>.v1.json` | FastAPI |

## Новый сервис за 6 шагов

1. Скопировать `services/vehicle` в `services/<name>`. Оставить `Dockerfile`, удалить бизнес-маршруты, переименовать порт по [contracts/README.md](../contracts/README.md#9-openapi-и-учебные-порты).
2. `settings = Settings.from_env(needs_database=True)`, `app = create_app(settings, title=..., not_found_code="<name>_not_found")`. Для routing БД нет: `needs_database=False` и `extra_ready_checks={"osrm": ...}`.
3. Положить миграции в `services/<name>/migrations/0001_*.sql`. Роль и БД `<name>_svc` / `<name>_db` уже созданы init-скриптом PostgreSQL.
4. Добавить в `lab2/compose.yaml` пару `<name>-migrate` и `<name>`: `DATABASE_URL` своей роли, `ON_BEHALF_ALLOWED_CALLERS` по контракту, лимиты CPU и памяти.
5. Добавить внешние пути `/v1/...` в `lab2/gateway/nginx.conf` с `auth_request`. Пути `/internal/*` в шлюз не добавлять.
6. Расширить `make smoke` проверками сервиса: владелец, 401, скрывающий 404, `/ready` при остановленной и замороженной БД, OpenAPI против контракта (O1).

## Отдельный запуск

```sh
make env && docker compose -f lab2/compose.yaml --env-file lab2/.env -p frp up -d --build --wait postgres auth vehicle
docker compose -f lab2/compose.yaml --env-file lab2/.env -p frp exec vehicle \
  python -c "import urllib.request as u;print(u.urlopen('http://127.0.0.1:8004/ready').read())"
```

Сервис поднимается только со своими зависимостями: своей БД, её миграцией и `auth` для JWKS. Остальные сервисы ему не нужны.

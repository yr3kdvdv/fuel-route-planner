# trip · сопровождение поездки (B6, #7)

Хранит поездку водителя: выбранную АЗС, геометрию маршрута текущей `route_version`, последнюю GPS-точку и оценку остатка. По точкам замечает пропуск остановки и отклонение от маршрута, запрашивает пересчёт через RabbitMQ и применяет ответ planner ровно один раз. Свои данные — `trip_db`. Чужие таблицы не читает: план берёт у planner по API, пересчёт получает событием. Контракт — [trip.v1.json](../../contracts/openapi/trip.v1.json), правила — [rest.md](../../contracts/rest.md#trip), [architecture.md, разделы 3–7](../../docs/architecture.md#3-путь-после-пропуска-очередь), [ADR 0002](../../docs/adr/0002-recalculation.md).

## Что видит водитель

| Шаг | Запрос | Ответ |
|---|---|---|
| Выбрал АЗС из плана 25 л | `POST /v1/trips {"plan_id", "selected_station_id": "st-node-170"}` | 201 `active`, «В пути», `route_version=1`, остаток 25 л |
| Проехал съезд (две точки дальше станции на 500 м) | `POST /v1/trips/{id}/positions` | 202 `replanning`, «Идёт пересчёт», `route_version=2` |
| Опрашивает поездку | `GET /v1/trips/{id}` | «Выберите АЗС» и новые варианты, или «Не удалось рассчитать маршрут», или «Подходящих АЗС нет» |

## Правила GPS ([app/rules.py](app/rules.py))

| Правило | Порог |
|---|---|
| Шум: точность | `accuracy_m > 50` |
| Шум: порядок | `recorded_at` не позже последней принятой точки |
| Шум: скачок | > 200 км/ч от последней принятой точки |
| Шум: откат проекции | `along_m` меньше прежнего более чем на 300 м |
| Пропуск | 2 принятые точки подряд: `along_m ≥ offset станции + 500` и `cross_track_m ≤ 100`, заезда не было (точка ближе 150 м к АЗС на скорости < 5 км/ч) |
| Отклонение | 2 принятые точки подряд с `cross_track_m > 150` → `off_route`, StopMissed не публикуется |
| Остаток | `база − (along_m − along базы) / 1000 × расход / 100`; база — топливо плана для v1, `result.fuel_l` применённого PlanReady в точке снимка (уже проеханное после снимка не возвращается) или ручное `fuel_l_manual` в точке ввода |
| Ручная поправка и рекомендации | `fuel_l_manual` меняет литры, для которых посчитан список. В `replanning`, `awaiting_selection`, `active` без выбора, `replan_failed`, `no_suitable_stations` — 202, новая `route_version`, StopMissed с `fuel.source=manual`, список скрыт до ответа; ответ на старую версию не применяется. В `active` с выбранной АЗС пересчёт только если до неё с новыми литрами не доехать с резервом. `PUT /selected-stop` отклоняет АЗС, недостижимую с текущей оценкой: 422 `beyond_range` |
| Повтор `seq` | возвращается прежний ответ: тот же код (202 для точки, начавшей пересчёт) и тело с тем же `miss_counter`, `position_result=duplicate`; в БД ничего не меняется. Точки, записанные до миграции 0002 (ответ не сохранён): код восстанавливается по `outbox` (StopMissed с тем же `request_id` и `route_version+1` → 202), тело — текущая поездка |

После `off_route` принимается только **новый** план от текущей позиции: прежний `plan_id` и план, первая точка которого дальше 1000 м (`ROUTING_MAX_SNAP_M`) от последней точки водителя, — 422 `validation_failed` (`not_a_new_plan`, `not_from_current_position`). Финиш поездки не меняется: план к другому финишу (дальше 50 м от прежнего) — 422 `other_destination`.

Уточнение к разделу 5: точка в 150 м от отслеживаемой АЗС не считается отклонением. Станции стоят на съездах (st-node-170 в 200 м от трассы), иначе водитель, заехавший заправиться, через две точки получил бы `off_route`. Нашёл тест на заезд.

`along_m` и `cross_track_m` считаются на эллипсоиде WGS 84 (локальные радиусы кривизны в середине каждого отрезка), как `offset_along_route_m` у catalog (PostGIS geography). Сфера среднего радиуса дала бы на трассе юг–север ошибку около 100 м на 170 км — пятую часть порога 500 м.

## Пересчёт через очередь

1. **Пропуск.** В одной транзакции trip поднимает `route_version`, ставит `replanning` и `pending_since=now()`, сбрасывает выбор и пишет StopMissed.v1 в `outbox`. Снимок события: позиция, остаток (`estimated` или `manual`), финиш, ограничения, `behind_station_ids`, `source_plan_id`, `owner_sub`.
2. **Отправка.** Ретранслятор (`frp_platform.bus.OutboxRelay`) берёт строки `FOR UPDATE SKIP LOCKED`. Он публикует их в `frp.events` с `mandatory` и ждёт подтверждения брокера. Только после подтверждения ставится `published_at`. Если брокер не принял сообщение или его некуда доставить, строка остаётся в `outbox` с `last_error` и уходит в следующем круге.
3. **Применение PlanReady.v1** (очередь `trip.plan_ready.v1`, ACK после COMMIT):
   - сначала `INSERT inbox (event_id) ON CONFLICT DO NOTHING`: тот же `event_id` второй раз ничего не меняет;
   - затем `UPDATE trips … WHERE trip_id=$t AND status='replanning' AND route_version=$v` и `INSERT plan_applications (trip_id, route_version)` с первичным ключом как второй защитой;
   - 0 строк → `stale_plan_ready` (версия уже другая) или `duplicate_plan_ready`, ACK, поездка не меняется.
4. **Сторож.** Каждые 5 с: `replanning` старше 120 с → `replan_failed` (`replan_timeout`). Водитель не ждёт вечно, даже если брокер или planner недоступны. Поздний ответ после этого не применяется.
5. **Ошибки сообщений.** Неразбираемое сообщение или чужая версия события — `reject` в `trip.plan_ready.v1.dlq`. Сообщение, при обработке которого `trip_db` недоступна, копируется в `.retry` с задержкой 5 с.

## Запуск отдельно

```sh
docker build -f lab2/services/trip/Dockerfile -t frp/trip:dev lab2
docker run --rm -p 8006:8006 --env-file trip.env frp/trip:dev   # переменные ниже, без секретов в Git
```

| Переменная | Значение |
|---|---|
| `DATABASE_URL` | `postgresql://trip_svc:…@postgres:5432/trip_db`, миграции `python -m frp_platform.migrate migrations` |
| `RABBITMQ_URL` | `amqp://frp:…@rabbitmq:5672/frp` (пароль не логируется) |
| `PLANNER_URL`, `AUTH_TOKEN_URL` | planner (`GET /internal/v1/plans/{id}`) и выдача сервисного токена |
| `TRIP_CLIENT_ID=svc:trip`, `TRIP_CLIENT_SECRET` | клиент компонента доступа |
| `JWKS_URL`, `JWT_ISSUER` | проверка пользовательских токенов |
| `PLANNER_TIMEOUT_S=3`, `AUTH_TIMEOUT_S=2` | таймауты зависимостей: 504 `planner_timeout`, 502 `planner_error` |
| `TRIP_REPLAN_TIMEOUT_S=120`, `TRIP_WATCHDOG_INTERVAL_S=5` | сторож |
| `TRIP_RETRY_DELAY_S=5`, `TRIP_TIMEZONE=Europe/Bucharest` | повтор при недоступной БД; зона для `pending.since` |

`/health` — процесс жив. `/ready` — 503, если `trip_db` недоступна. Брокер показан в `checks.broker`, но не делает сервис неготовым ([contracts/README.md, раздел 7](../../contracts/README.md#7-проверки-здоровья)): поездку и точки можно принимать без брокера, события ждут в `outbox`.

## Проверки

- `make test` → `trip-test`: правила (22 чистых теста) и живой процесс trip с одноразовыми `trip_db` и RabbitMQ (29 тестов, из них 9 — контрпримеры ревью d8e395c и 753ead6, включая обновление БД с 0001 на 0002). Тест играет роль компонента доступа и planner. Проверяются: выбор после перезапуска, три точки, шум, порог, отклонение, ручная поправка, 401, скрывающий 404, 422, 502/504 planner, 503 без БД, брокер недоступен → `replan_failed`, подтверждение брокера, применение один раз, повтор, поздний ответ, DLQ, логи с `request_id`.
- `make e2e`: настоящий planner и брокер на отдельных контейнерах ([tests/e2e/run.sh](../../tests/e2e/run.sh)).
- `make contracts` → K4.trip: OpenAPI кода совпадает с контрактом, включая условия `if/then`.

## Не входит в B6

- Финиш (`completed`) не наступает автоматически: деталь вне B0.
- Фоновая навигация не входит в задачу.
- trip и planner пока не в `compose.yaml` и шлюзе (как planner и routing в B5). Решение — в B8.

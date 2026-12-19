# ADR 0002 · Пересчёт: обычный расчёт по REST, пропуск остановки — через очередь

Статус: предложено (B0, Issue #1). Реализация — B5, B6 (#7), B7; результат проверки B6 — в разделе «Проверяемый отказ». Подробности — [architecture.md, разделы 3, 6, 7 и 8.2](../architecture.md#82-пересчёт-к-adr-0002).

## Контекст

Водитель у экрана ждёт план — нужен быстрый синхронный ответ. Trip по GPS замечает пропуск АЗС и не должен зависеть от planner при приёме точек. Бриф требует, чтобы повтор события не давал второго пересчёта для той же версии маршрута.

## Решение

- **Обычный расчёт — REST.** Цепочка `POST /v1/plans` → routing, vehicle, catalog, бюджет 8 с.
- **Пропуск — очередь.** Trip в одной транзакции делает `route_version+1`, `replanning`, `pending_since=now()` и пишет StopMissed.v1 в outbox. Далее relay → RabbitMQ (publisher confirms) → planner.
- **Planner.** Дедуп по UNIQUE `(trip_id, route_version, 'StopMissed')`. Результат вместе с геометрией нового маршрута и PlanReady.v1 пишется атомарно, ACK — после COMMIT.
- **Аренда.** Захват с `lease_until` = 15 с; свежая аренда → копия в `.retry` (5 с) без счёта; tx2 с fencing `attempt=$my_attempt`; outbox PlanReady UNIQUE `(trip_id, route_version)`.
- **Применение в trip.** Условный `UPDATE … WHERE status='replanning' AND route_version=$v`: применяется один раз и только к ожидающей версии. Клиент опрашивает `GET /v1/trips/{id}`.
- **Повторы.** Копия в `.retry` с `expiration` 5 с / 30 с (через DLX обратно в основную очередь), ACK оригинала. Не больше 3 попыток, включая падения после tx1, затем огороженный PlanReady `failed`. Неразбираемые — `reject` в DLQ. Худшее время 98 с меньше сторожа 120 с от `pending_since`.

## Альтернатива

| Критерий | Прямой REST trip → planner (отклонён) | Очередь для пропуска (выбрано) |
|---|---|---|
| Задержка | 0.5–2 с (оценка) | 1–5 с до экрана (оценка: relay + опрос) |
| planner недоступен | приём GPS ждёт или trip пишет свою очередь | событие ждёт в outbox или очереди, GPS принимается |
| Повтор и дубль | повтор HTTP считает дважды | дедуп по ключу и inbox |
| Объём кода | один HTTP-клиент | outbox и relay ×2, inbox, retry/DLQ, сторож: 400–600 строк (оценка) |

Очередь для всего тоже отклонена: синхронный план быстрее, а его повтор безопасен.

## Цена

На 1–3 с дольше до экрана и сотни строк инфраструктуры. Порядок сообщений не гарантирован, поэтому защита — `route_version`, а не порядок прихода.

## Проверяемый отказ

Проверка в #7 по API и БД:
- **Сбой planner после COMMIT до ACK** → один план.
- **Повтор StopMissed** → один план.
- **PlanReady v2 приходит, когда trip ждёт v3** → 0 строк, `stale_plan_ready`, затем v3 применяется один раз.
- **Три неудачные попытки** → `replan_failed`.

**Проверено в B6** (`make e2e`, отдельные контейнеры, настоящий RabbitMQ; [tests/e2e/run.sh](../../tests/e2e/run.sh)):
- Повтор StopMissed v2 (тот же `event_id` дважды в очереди) и падение planner после COMMIT до ACK (код выхода 70). Повторная доставка нашла конечный ключ, расчёта не было. В `plan_requests` строка v2 одна, `ready`, `attempt=1`, в `outbox` planner один PlanReady v2.
- PlanReady v2 пришёл, когда trip ждал v3. Итог: `inbox` (2, `stale_plan_ready`) с одним `event_id`, `plan_applications` только (3, `ready`), `GET` — `awaiting_selection` v3. Поздний PlanReady v2 с новым `event_id` и повтор PlanReady v3 оставили ответ API и строки БД без изменений.
- routing остановлен: 3 попытки (задержки 1 и 2 с в e2e), в `plan_requests` (4, `failed`, 3, `routing_error`), trip — `replan_failed`. После `POST /replan` v5 применена.
- Доказано число **применений**: не больше одного на `route_version`. Однократность **вычисления** не обещается: v4 считалась трижды.

**Проверено в B7** (`make faults`, F1 и F3; [tests/faults/run.sh](../../tests/faults/run.sh)):
- Брокер остановлен: GPS принимается (P3 → 202 `replanning` v2 за 0.004 с), `/ready` trip и planner 200 с `broker=down` (необязательная зависимость), StopMissed v2 ждёт в outbox trip (`last_error=BrokerDown`). Строка `event_not_published` несёт `trip_id`, `route_version`, `request_id` (до исправления — только `event_id`, Codex D1). После старта брокера план применён через 7 с, ровно один раз: `plan_applications` [(2, ready)], `plan_requests` [(2, ready, 1)].
- Брокер остановлен во время расчёта planner (F3b): результат сохранён, PlanReady ждёт в outbox planner (`BrokerDown`), после старта брокера план применён один раз через 5.4 с.
- Брокер заморожен (`docker pause`, F3c; Codex D5). До исправления relay публиковал внутри транзакции БД в потоке пула: `idle in transaction` 14.4 с, ложные `database_unavailable / DeadlineExceeded`, Publisher закрывался из другого потока. Теперь relay работает в три шага — claim с арендой `claimed_until` и идентификатором захвата `claim_id` (миграции trip 0005, planner 0003), публикация без транзакции в своём потоке (heartbeat публикатора 5 с, отказ примерно за 16–20 с), условная отметка. Итог: 0.0 с `idle in transaction`, 0 ложных отказов БД, попытка записана через 15.9 с, API отвечает, после разморозки одно применение. Все отметки результата условны по `claim_id` своего раунда (Codex D6): relay с истёкшей арендой не снимает и не отмечает захват того, кто перехватил строку (тест trip `test_9_review_e949eae.py` на PostgreSQL).
- Сторож (F3d, `TRIP_REPLAN_TIMEOUT_S=8`): planner остановлен, `replan_failed` `replan_timeout` за 8.8 с. Поздний PlanReady v2 после возврата planner не применён (0 строк `plan_applications`), `POST /replan` → v3 применена один раз.
- routing завис (`docker pause`): `POST /v1/plans` → 504 `routing_timeout` за 3.0 с (предел 3 с, бюджет 8 с), остановлен — 502 `routing_error` за 0.005 с; заголовок называет зависимость, а не «Внутренняя ошибка» (исправлено в B7).

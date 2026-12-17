"""Recalculation after a missed stop (B6, #7): StopMissed.v1 in, PlanReady.v1 out.
ADR 0002 and lab2/docs/architecture.md, sections 3 and 7.

Per delivery (manual ACK, always after the database COMMIT):

  tx1  INSERT plan_requests (trip_id, route_version, 'StopMissed') … ON CONFLICT DO UPDATE
       attempt + 1, lease_until = now() + 15 s — only when the row is `processing`, its lease
       expired and attempt < 3. RETURNING attempt.
         row        → this delivery owns attempt N and calculates
         0 rows, final status    → no calculation: published_at = NULL on the stored PlanReady
                                   (the SAME event_id goes out again), ACK
         0 rows, fresh lease     → another delivery is calculating: copy to .retry (5 s,
                                   not counted), ACK
         0 rows, expired, attempt=3 → three crashes after tx1: fenced `failed`
                                   (attempts_exhausted) + PlanReady failed, ACK
  calc the same code as POST /v1/plans (routing, vehicle with X-On-Behalf-Of = owner_sub,
       catalog), stations of behind_station_ids excluded by id (behind_position)
  tx2  UPDATE plan_requests SET status=… WHERE … AND status='processing' AND attempt=N
       (fencing) + INSERT plans + INSERT outbox PlanReady.v1, one COMMIT; 0 rows → lost_lease,
       the result is dropped. Then ACK.
  failure of a dependency → attempt < 3: release the lease (fenced), copy to .retry with 5 s /
       30 s, ACK; attempt 3 or a permanent error (no_route): fenced `failed` + PlanReady failed.
       `partial` without a candidate is a failed attempt, never "no stations".
  planner_db unavailable → copy to .retry with 30 s, not counted, ACK.
  unparsable message or unknown version → reject → planner.stop_missed.v1.dlq.

Recalculating twice after a crash is allowed; the guarantee is one stored result and one
PlanReady per key, and trip applies at most one. Test-only fault point:
PLANNER_FAULT=crash_after_commit makes the process exit right after tx2 COMMIT, before ACK.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, model_validator

from frp_platform import bus
from frp_platform.errors import ProblemError
from frp_platform.logs import request_id_var
from frp_platform.types import json_number

from .planning import NoCandidatesButUnchecked

log = logging.getLogger("planner")
UUID_RE = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
DT_RE = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$"
Uuid = Annotated[str, Field(pattern=UUID_RE)]
STOP_MISSED_QUEUE, STOP_MISSED_KEY = "planner.stop_missed.v1", "trip.stop_missed.v1"
PLAN_READY_KEY = "planner.plan_ready.v1"
FAILED_CODES = {"routing_timeout", "routing_error", "catalog_timeout", "catalog_error",
                "vehicle_timeout", "vehicle_error", "partial_dependency_timeout",
                "partial_dependency_failure", "no_route", "attempts_exhausted"}
FAILED_TEXT = {
    "routing_timeout": "Сервис маршрутов не ответил вовремя.",
    "routing_error": "Сервис маршрутов недоступен или ответил ошибкой.",
    "catalog_timeout": "Каталог АЗС не ответил вовремя.",
    "catalog_error": "Каталог АЗС недоступен или ответил ошибкой.",
    "vehicle_timeout": "Сервис профиля авто не ответил вовремя.",
    "vehicle_error": "Сервис профиля авто ответил ошибкой.",
    "partial_dependency_timeout": "Часть станций не проверена: сервис маршрутов не ответил вовремя.",
    "partial_dependency_failure": "Часть станций не проверена: сервис маршрутов ответил ошибкой.",
    "no_route": "От текущей позиции до финиша нет дорожного маршрута.",
    "attempts_exhausted": "Три попытки расчёта прервались.",
}
STRICT = ConfigDict(extra="forbid", strict=True)
Num = json_number


class _Point(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: Num(ge=-90, le=90)
    lon: Num(ge=-180, le=180)


class _Position(_Point):
    accuracy_m: Num(ge=0)
    recorded_at: Annotated[str, Field(pattern=DT_RE, strict=True)]
    along_m: Num(ge=0)


class _Fuel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fuel_l: Num(ge=0)
    source: Literal["estimated", "manual"]


class _Constraints(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fuel_type: Literal["petrol", "diesel", "lpg", "cng", "electric"]
    tank_l: Num(gt=0)
    consumption_l_per_100km: Num(gt=0)
    reserve_l: Num(ge=0)
    max_detour_min: Num(ge=0)
    timezone: Annotated[str, Field(min_length=1, strict=True)]


class StopMissedIn(BaseModel):
    """StopMissed.v1.schema.json: additionalProperties=false, every field required."""
    model_config = ConfigDict(extra="forbid")
    event_id: Annotated[Uuid, Field(strict=True)]
    event_type: Literal["StopMissed.v1"]
    occurred_at: Annotated[str, Field(pattern=DT_RE, strict=True)]
    trip_id: Annotated[Uuid, Field(strict=True)]
    route_version: Annotated[StrictInt, Field(ge=2)]
    request_id: Annotated[Uuid, Field(strict=True)]
    owner_sub: Annotated[str, Field(min_length=1, strict=True)]
    trigger: Literal["stop_missed", "manual_retry"]
    missed_station_id: Annotated[str, Field(strict=True)] | None
    source_plan_id: Annotated[Uuid, Field(strict=True)]
    behind_station_ids: list[Annotated[str, Field(min_length=1, strict=True)]]
    position: _Position
    fuel: _Fuel
    destination: _Point
    remaining_route_distance_m: Num(ge=0)
    constraints: _Constraints

    @model_validator(mode="after")
    def missed_when_stop_missed(self):
        if self.trigger == "stop_missed" and not self.missed_station_id:
            raise ValueError("missed_station_id is required for trigger=stop_missed")
        return self


def failure_code(exc: BaseException) -> tuple[str, bool]:
    """→ (PlanReady reason code, permanent?). Contract codes of POST /v1/plans map 1:1."""
    if isinstance(exc, ProblemError):
        if exc.code == "no_route":
            return "no_route", True
        if exc.code in FAILED_CODES:
            return exc.code, False
        if exc.status in (404, 422):  # the snapshot itself is refused by vehicle: retry won't help
            return "vehicle_error", True
        return "routing_error", False  # e.g. the access component is down: temporary
    if isinstance(exc, ValidationError):
        return "vehicle_error", True
    return "attempts_exhausted", False  # an unexpected error: retried, then given up honestly


class Worker:
    """The consumer callback of planner.stop_missed.v1 (runs in the consumer thread; the
    calculation runs on the service's event loop, where its HTTP client lives)."""

    def __init__(self, *, db, compute, store_plan, plan_in, loop_ref, relay_ref, timezone: str,
                 lease_s: float, delays_ms: list[int], busy_ms: int, db_retry_ms: int,
                 fault: str | None):
        self.db, self.compute, self.store_plan, self.plan_in = db, compute, store_plan, plan_in
        self.loop_ref, self.relay_ref, self.tz = loop_ref, relay_ref, timezone
        self.lease_s, self.delays_ms, self.busy_ms, self.db_retry_ms = lease_s, delays_ms, busy_ms, db_retry_ms
        self.fault = fault

    # --- SQL -----------------------------------------------------------------------------------

    def tx1(self, conn, ev: StopMissedIn):
        key = (ev.trip_id, ev.route_version)
        row = conn.execute(
            "INSERT INTO plan_requests (trip_id, route_version, event_type, status, attempt, lease_until,"
            " source_event_id, owner_sub, request_id)"
            " VALUES (%s, %s, 'StopMissed', 'processing', 1, now() + make_interval(secs => %s), %s, %s, %s)"
            " ON CONFLICT (trip_id, route_version, event_type) DO UPDATE"
            "   SET attempt = plan_requests.attempt + 1,"
            "       lease_until = now() + make_interval(secs => %s), updated_at = now()"
            "   WHERE plan_requests.status = 'processing' AND plan_requests.lease_until < now()"
            "     AND plan_requests.attempt < 3"
            " RETURNING attempt",
            (*key, self.lease_s, ev.event_id, ev.owner_sub, ev.request_id, self.lease_s)).fetchone()
        if row is not None:
            return "claimed", row[0]
        status, attempt, fresh = conn.execute(
            "SELECT status, attempt, lease_until > now() FROM plan_requests"
            " WHERE trip_id = %s AND route_version = %s AND event_type = 'StopMissed' FOR UPDATE",
            key).fetchone()
        if status != "processing":
            conn.execute("UPDATE outbox SET published_at = NULL WHERE trip_id = %s AND route_version = %s", key)
            return "final", attempt
        if fresh:
            return "busy", attempt
        done = conn.execute(
            "UPDATE plan_requests SET status = 'failed', reason = 'attempts_exhausted', updated_at = now()"
            " WHERE trip_id = %s AND route_version = %s AND event_type = 'StopMissed'"
            "   AND status = 'processing' AND attempt = 3 AND lease_until < now()", key).rowcount
        if done:
            self._outbox(conn, self.plan_ready_failed(ev, 3, "attempts_exhausted"))
        return "exhausted", attempt

    def _fence(self, conn, ev, attempt: int, sets: str, params: tuple = ()) -> bool:
        return conn.execute(
            f"UPDATE plan_requests SET {sets}, updated_at = now()"
            " WHERE trip_id = %s AND route_version = %s AND event_type = 'StopMissed'"
            "   AND status = 'processing' AND attempt = %s",
            (*params, ev.trip_id, ev.route_version, attempt)).rowcount == 1

    def _outbox(self, conn, event: dict) -> None:
        conn.execute(
            "INSERT INTO outbox (event_id, event_type, routing_key, trip_id, route_version, request_id, body)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (trip_id, route_version) DO NOTHING",
            (event["event_id"], event["event_type"], PLAN_READY_KEY, event["trip_id"],
             event["route_version"], event["request_id"], _jsonb(event)))

    def tx2(self, conn, ev, attempt: int, full: dict) -> bool:
        status = "no_suitable_stations" if full["status"] == "no_suitable_stations" else "ready"
        # fence first: a delivery whose lease was taken over writes nothing at all
        if not self._fence(conn, ev, attempt, "status = %s", (status,)):
            return False
        self.store_plan(conn, full, ev.owner_sub, ev.request_id)  # plans row before the FK
        conn.execute("UPDATE plan_requests SET plan_id = %s WHERE trip_id = %s AND route_version = %s"
                     " AND event_type = 'StopMissed'", (full["plan_id"], ev.trip_id, ev.route_version))
        self._outbox(conn, self.plan_ready(ev, attempt, full))
        return True

    def tx_failed(self, conn, ev, attempt: int, code: str) -> bool:
        if not self._fence(conn, ev, attempt, "status = 'failed', reason = %s", (code,)):
            return False
        self._outbox(conn, self.plan_ready_failed(ev, attempt, code))
        return True

    # --- events ----------------------------------------------------------------------------------

    def _envelope(self, ev, attempt: int) -> dict:
        return {"event_id": str(uuid.uuid4()), "event_type": "PlanReady.v1",
                "occurred_at": datetime.now(ZoneInfo(self.tz)).isoformat(timespec="seconds"),
                "trip_id": ev.trip_id, "route_version": ev.route_version, "request_id": ev.request_id,
                "causation_event_id": ev.event_id, "attempt": attempt}

    def plan_ready_failed(self, ev, attempt: int, code: str) -> dict:
        return {**self._envelope(ev, attempt), "status": "failed", "completeness": None,
                "plan_id": None, "result": None,
                "reason": {"code": code, "message": FAILED_TEXT[code] + " Не удалось рассчитать маршрут."}}

    def plan_ready(self, ev, attempt: int, full: dict) -> dict:
        from .geometry import encode_polyline  # noqa: PLC0415 - small pure helper
        no = full["status"] == "no_suitable_stations"
        cands = [{"rank": c["rank"], "station_id": c["station_id"], "name": c["name"],
                  "location": c["location"], "offset_along_route_m": c["offset_along_route_m"],
                  "distance_to_station_m": c["distance_to_station_m"], "arrival_at": c["arrival_at"],
                  "timezone": c["timezone"], "hours_status": c["hours_status"],
                  "hours_text": c["display"]["hours"], "fuel_at_arrival_l": c["fuel_at_arrival_l"],
                  "detour_s": c["detour_s"], "warnings": c["warnings"], "explanation": c["explanation"]}
                 for c in full["candidates"]]
        excl = []
        for e in full["excluded"]:
            item = {"station_id": e["station_id"], "reasons": e["reasons"],
                    "offset_along_route_m": 0 if "behind_position" in e["reasons"] else e["offset_along_route_m"],
                    "explanation": e["explanation"]}
            for k in ("distance_to_station_m", "fuel_at_arrival_l"):
                if k in e:
                    item[k] = e[k]
            excl.append(item)
        route = full["route"]
        return {**self._envelope(ev, attempt),
                "status": "no_suitable_stations" if no else "ready",
                "completeness": full["completeness"], "plan_id": full["plan_id"],
                "result": {"plan_status": full["status"], "fuel_l": full["fuel"]["fuel_l"],
                           "reserve_l": full["fuel"]["reserve_l"], "range_m": full["fuel"]["range_m"],
                           "route": {"geometry_polyline": encode_polyline(route["geometry"]["coordinates"]),
                                     "distance_m": route["distance_m"], "duration_s": route["duration_s"]},
                           "candidates": cands, "excluded": excl,
                           "unchecked_station_ids": full["unchecked_station_ids"]},
                "reason": full["reason"] if no else None}

    # --- the callback ------------------------------------------------------------------------------

    def handle(self, d: bus.Delivery) -> None:
        try:
            ev = StopMissedIn.model_validate(json.loads(d.body, parse_float=Decimal))
        except (ValueError, ValidationError) as exc:
            reason = exc.errors()[0].get("type") if isinstance(exc, ValidationError) else "not_json"
            log.error("event_rejected", extra={"code": "schema_violation", "reason": str(reason),
                                               "event_id": str(getattr(d.props, "message_id", None))})
            d.reject()
            return
        token = request_id_var.set(ev.request_id)
        try:
            self._handle(d, ev)
        finally:
            request_id_var.reset(token)

    def _ids(self, ev) -> dict:
        return {"trip_id": ev.trip_id, "event_id": ev.event_id, "route_version": ev.route_version}

    def _db(self, fn):
        return self.db.run(fn, timeout_s=10)

    def _handle(self, d, ev: StopMissedIn) -> None:
        ids = self._ids(ev)
        try:
            outcome, attempt = self._db(lambda conn: self.tx1(conn, ev))
        except ProblemError:
            log.error("planner_db_unavailable_retry", extra={**ids, "code": "database_unavailable"})
            d.retry(self.db_retry_ms)
            return
        if outcome == "final":
            log.info(f"replan_duplicate key final, PlanReady re-sent, attempt={attempt}",
                     extra={**ids, "code": "duplicate_stop_missed"})
            self._nudge()
            d.ack()
            return
        if outcome == "busy":
            log.info("replan_busy lease held by another delivery", extra={**ids, "code": "lease_busy"})
            d.retry(self.busy_ms)
            return
        if outcome == "exhausted":
            log.error("replan_failed attempts_exhausted", extra={**ids, "code": "attempts_exhausted"})
            self._nudge()
            d.ack()
            return
        log.info(f"replan_started attempt={attempt} trigger={ev.trigger} missed={ev.missed_station_id}",
                 extra={**ids, "code": "replan_started"})
        try:
            full = self._calculate(ev)
        except Exception as exc:  # noqa: BLE001 - every failure has a contract code below
            self._failed_attempt(d, ev, attempt, exc)
            return
        try:
            won = self._db(lambda conn: self.tx2(conn, ev, attempt, full))
        except ProblemError:
            log.error("planner_db_unavailable_retry", extra={**ids, "code": "database_unavailable"})
            d.retry(self.db_retry_ms)
            return
        if not won:
            log.warning(f"lost_lease attempt={attempt}: result dropped", extra={**ids, "code": "lost_lease"})
            d.ack()
            return
        log.info(f"replan_stored plan_id={full['plan_id']} status={full['status']} attempt={attempt}",
                 extra={**ids, "code": full["status"]})
        if self.fault == "crash_after_commit":
            # test-only fault point (make e2e): result and PlanReady are committed, the
            # StopMissed is NOT acknowledged; RabbitMQ redelivers it to the next process
            log.error("fault_injected crash after COMMIT, before ACK", extra={**ids, "code": "fault_injected"})
            logging.shutdown()
            os._exit(70)
        self._nudge()
        d.ack()

    def _calculate(self, ev: StopMissedIn) -> dict:
        c = ev.constraints
        body = self.plan_in.model_validate({
            "origin": {"lat": ev.position.lat, "lon": ev.position.lon},
            "destination": {"lat": ev.destination.lat, "lon": ev.destination.lon},
            "departure_at": ev.position.recorded_at,
            "vehicle": {"fuel_type": c.fuel_type, "tank_l": c.tank_l,
                        "consumption_l_per_100km": c.consumption_l_per_100km},
            "fuel": {"fuel_l": ev.fuel.fuel_l}, "reserve_l": c.reserve_l, "max_detour_min": c.max_detour_min})
        coro = self.compute(body, ev.owner_sub, ev.request_id,
                            behind=frozenset(ev.behind_station_ids), recalculation=True)
        future = asyncio.run_coroutine_threadsafe(coro, self.loop_ref())
        try:
            return future.result(timeout=self.lease_s - 1)
        except TimeoutError:
            future.cancel()
            raise ProblemError(504, "routing_timeout", "Расчёт не уложился в аренду.")

    def _failed_attempt(self, d, ev, attempt: int, exc: BaseException) -> None:
        ids = self._ids(ev)
        if isinstance(exc, NoCandidatesButUnchecked):  # never raised by compute; kept for safety
            exc = ProblemError(504 if exc.timeout else 502,
                               "partial_dependency_timeout" if exc.timeout else "partial_dependency_failure", "")
        code, permanent = failure_code(exc)
        if not isinstance(exc, ProblemError):
            log.error("replan_unexpected_error", exc_info=exc, extra=ids)
        try:
            if permanent or attempt >= 3:
                won = self._db(lambda conn: self.tx_failed(conn, ev, attempt, code))
                log.error(f"replan_failed attempt={attempt} permanent={permanent}" + ("" if won else " lost_lease"),
                          extra={**ids, "code": code})
                self._nudge()
                d.ack()
                return
            self._db(lambda conn: self._fence(conn, ev, attempt, "lease_until = now()"))
        except ProblemError:
            log.error("planner_db_unavailable_retry", extra={**ids, "code": "database_unavailable"})
            d.retry(self.db_retry_ms)
            return
        delay = self.delays_ms[min(attempt, len(self.delays_ms)) - 1]
        log.warning(f"replan_attempt_failed attempt={attempt} retry_in_ms={delay}", extra={**ids, "code": code})
        d.retry(delay)

    def _nudge(self) -> None:
        relay = self.relay_ref()
        if relay is not None:
            relay.nudge()


def _jsonb(value):
    from psycopg.types.json import Jsonb  # noqa: PLC0415
    return Jsonb(value)

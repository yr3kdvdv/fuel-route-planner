"""trip service (B6, #7): the driver's trip, the selected stop, GPS points, missed stops and
the recalculation through the queue. Contract: lab2/contracts/openapi/trip.v1.json, rules in
lab2/contracts/rest.md (trip) and lab2/docs/architecture.md (sections 3–7), ADR 0002.

    POST /v1/trips              plan from planner GET /internal/v1/plans/{id} (svc:trip +
                                X-On-Behalf-Of) → route_version 1, geometry and station offsets
    PUT  /v1/trips/{id}/selected-stop   select a candidate; from off_route with a new plan_id
    POST /v1/trips/{id}/positions       GPS rules (app.rules); a miss writes, in ONE transaction,
                                route_version + 1, status=replanning, pending_since and the
                                StopMissed.v1 outbox row → 202
    POST /v1/trips/{id}/replan  manual retry from replan_failed / no_suitable_stations
    GET  /v1/trips/{id}         what the client polls: waiting, success, error

Background (started with the process, never at import):
    relay     outbox → RabbitMQ frp.events, publisher confirms (frp_platform.bus.OutboxRelay)
    consumer  trip.plan_ready.v1: inbox by event_id, then the conditional
              UPDATE trips … WHERE status='replanning' AND route_version=$v and
              INSERT plan_applications in the same transaction, ACK after COMMIT.
              0 rows → stale_plan_ready / duplicate_plan_ready, ACK, the trip is unchanged.
    watchdog  replanning older than TRIP_REPLAN_TIMEOUT_S (120 s) → replan_failed
              (replan_timeout): the driver never waits forever.

Configuration (environment only; secrets are never logged):
  PLANNER_URL, AUTH_TOKEN_URL, TRIP_CLIENT_ID=svc:trip, TRIP_CLIENT_SECRET, RABBITMQ_URL
  PLANNER_TIMEOUT_S=3, AUTH_TIMEOUT_S=2, TRIP_REPLAN_TIMEOUT_S=120, TRIP_WATCHDOG_INTERVAL_S=5,
  TRIP_RETRY_DELAY_S=5 (trip_db down while applying PlanReady), TRIP_TIMEZONE=Europe/Bucharest
  plus the template's DATABASE_URL, JWKS_URL, JWT_ISSUER.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import (BaseModel, BeforeValidator, ConfigDict, Field, StrictInt, ValidationError,
                      WithJsonSchema)
from pydantic_core import PydanticCustomError

from frp_platform import bus
from frp_platform.app import create_app
from frp_platform.auth import Principal, user_principal
from frp_platform.config import ConfigError, Settings
from frp_platform.errors import ProblemError, problem_responses
from frp_platform.logs import request_id_var
from frp_platform.types import json_number

from . import events, geo, rules
from .deps import DepConfig, Deps

log = logging.getLogger("trip")
settings = Settings.from_env(needs_database=True)


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, "").strip() or default
    if not value:
        raise ConfigError(f"missing required environment variable {name}")
    return value


def _positive(name: str, default: str) -> float:
    try:
        value = float(_env(name, default))
    except ValueError:
        raise ConfigError(f"environment variable {name} must be a number") from None
    if not value > 0:
        raise ConfigError(f"environment variable {name} must be > 0")
    return value


TRIP_TZ = _env("TRIP_TIMEZONE", "Europe/Bucharest")
try:
    ZoneInfo(TRIP_TZ)
except (ZoneInfoNotFoundError, ValueError):
    raise ConfigError("environment variable TRIP_TIMEZONE must be an IANA zone") from None
REPLAN_TIMEOUT_S = _positive("TRIP_REPLAN_TIMEOUT_S", "120")
WATCHDOG_INTERVAL_S = _positive("TRIP_WATCHDOG_INTERVAL_S", "5")
RETRY_DELAY_MS = int(_positive("TRIP_RETRY_DELAY_S", "5") * 1000)
RABBITMQ_URL = _env("RABBITMQ_URL")
STOP_MISSED_KEY, PLAN_READY_KEY = "trip.stop_missed.v1", "planner.plan_ready.v1"
PLAN_READY_QUEUE = "trip.plan_ready.v1"
deps = Deps(DepConfig(
    planner_url=_env("PLANNER_URL").rstrip("/"), token_url=_env("AUTH_TOKEN_URL"),
    client_id=_env("TRIP_CLIENT_ID", "svc:trip"), client_secret=_env("TRIP_CLIENT_SECRET"),
    planner_timeout_s=_positive("PLANNER_TIMEOUT_S", "3"),
    auth_timeout_s=_positive("AUTH_TIMEOUT_S", "2")))


class _Background:
    consumer: bus.Consumer | None = None
    relay: bus.OutboxRelay | None = None
    stop = threading.Event()


bg = _Background()
app = create_app(settings, title="trip · сопровождение поездки", not_found_code="trip_not_found",
                 optional_ready_checks={"broker": lambda: bool(bg.consumer and bg.consumer.up)})

# --- schemas (as in common.v1.json / trip.v1.json; make contracts K4 compares) ------------------

UUID_PATTERN = "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
DT_PATTERN = "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(\\.\\d+)?(Z|[+-]\\d{2}:\\d{2})$"
UUID_SCHEMA = {"type": "string", "format": "uuid", "pattern": UUID_PATTERN}
DATETIME_SCHEMA = {"type": "string", "format": "date-time", "pattern": DT_PATTERN,
                   "description": "ISO 8601 со смещением."}
UUID_RE, DT_RE = re.compile(UUID_PATTERN), re.compile(DT_PATTERN)
OFFSET_RE = re.compile(r"([+-])(\d{2}):(\d{2})$")
STATION_RE = r"^st-[a-z0-9.-]+$"
StationId = Annotated[str, Field(pattern=STATION_RE, description="Идентификатор станции каталога.")]


def _uuid_text(value):
    if not isinstance(value, str):
        raise PydanticCustomError("uuid_type", "Input should be a UUID string")
    if not UUID_RE.fullmatch(value):
        raise PydanticCustomError("uuid_parsing", "Input should be a lower-case UUID")
    return value


def _datetime_text(value):
    if not isinstance(value, str):
        raise PydanticCustomError("string_type", "Input should be a string")
    offset = OFFSET_RE.search(value)
    if not DT_RE.fullmatch(value) or (offset and (int(offset.group(2)) > 23 or int(offset.group(3)) > 59)):
        raise PydanticCustomError("datetime_format", "ISO 8601 date-time with an offset")
    try:
        datetime.fromisoformat(value).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise PydanticCustomError("datetime_format", "ISO 8601 date-time with an offset")
    return value


UuidIn = Annotated[str, BeforeValidator(_uuid_text), WithJsonSchema(UUID_SCHEMA)]
DateTimeIn = Annotated[str, BeforeValidator(_datetime_text), WithJsonSchema(DATETIME_SCHEMA)]
UuidOut = Annotated[str, WithJsonSchema(UUID_SCHEMA)]
DateTimeOut = Annotated[str, WithJsonSchema(DATETIME_SCHEMA)]
Version = Annotated[StrictInt, Field(ge=1)]


class TripIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: UuidIn
    selected_station_id: StationId = None


class SelectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    station_id: StationId
    expected_route_version: Version
    plan_id: UuidIn = None


class PositionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seq: Annotated[StrictInt, Field(ge=0, description="Монотонный номер точки.")]
    lat: json_number(ge=-90, le=90)
    lon: json_number(ge=-180, le=180)
    accuracy_m: json_number(ge=0, description="Метры точности GPS.")
    recorded_at: DateTimeIn
    fuel_l_manual: json_number(ge=0, description="Литры, ручная коррекция.") = None


class ReplanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_route_version: Version


class PointOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: Annotated[float, Field(ge=-90, le=90, description="Широта WGS 84, градусы.")]
    lon: Annotated[float, Field(ge=-180, le=180, description="Долгота WGS 84, градусы.")]


class LastPosition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: Annotated[float, Field(ge=-90, le=90)]
    lon: Annotated[float, Field(ge=-180, le=180)]
    along_m: Annotated[float, Field(ge=0, description="Метры вдоль маршрута.")]
    cross_track_m: Annotated[float, Field(ge=0, description="Метры от линии.")]
    recorded_at: DateTimeOut


class Pending(BaseModel):
    model_config = ConfigDict(extra="forbid")
    route_version: Annotated[int, Field(ge=2, description="Ожидающая версия.")]
    since: Annotated[str, WithJsonSchema({k: v for k, v in DATETIME_SCHEMA.items() if k != "description"})]
    event_id: UuidOut
    behind_station_ids: list[StationId]


class NoSuitableReason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: Literal["no_stations_in_corridor", "no_matching_fuel", "all_beyond_range",
                  "all_exceed_detour", "all_closed_at_arrival", "mixed"]
    message: Annotated[str, Field(min_length=1)]


class LastError(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: Literal["routing_timeout", "routing_error", "catalog_timeout", "catalog_error",
                  "vehicle_timeout", "vehicle_error", "partial_dependency_timeout",
                  "partial_dependency_failure", "no_route", "replan_timeout", "attempts_exhausted"]
    message: Annotated[str, Field(min_length=1)]


class CandidateDisplay(BaseModel):
    model_config = ConfigDict(extra="forbid")
    distance: str
    fuel_at_arrival: str
    detour: str
    arrival_local: str
    hours: str


class TripCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rank: Annotated[int, Field(ge=1)]
    station_id: StationId
    name: str
    offset_along_route_m: Annotated[float, Field(ge=0)]
    location: PointOut
    distance_to_station_m: Annotated[float, Field(ge=0)]
    arrival_at: DateTimeOut
    timezone: Annotated[str, Field(min_length=1)]
    hours_status: Literal["open", "unknown"]
    hours_text: Annotated[str, Field(min_length=1)]
    fuel_at_arrival_l: Annotated[float, Field(ge=0)]
    detour_s: float
    warnings: list[str]
    explanation: Annotated[str, Field(min_length=1)]
    display: CandidateDisplay


STATUS_TEXT = {"replanning": "Идёт пересчёт", "awaiting_selection": "Выберите АЗС",
               "no_suitable_stations": "Подходящих АЗС нет",
               "replan_failed": "Не удалось рассчитать маршрут",
               "off_route": "Вы отклонились от маршрута", "completed": "Поездка завершена"}


class TripDisplay(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status_text: Literal["В пути", "Топлива хватает до финиша", "Идёт пересчёт", "Выберите АЗС",
                         "Подходящих АЗС нет", "Не удалось рассчитать маршрут",
                         "Вы отклонились от маршрута", "Поездка завершена"]
    reason_text: str = None
    fuel_estimate: str = None


def _text_if(status: str, text: str) -> dict:
    return {"if": {"properties": {"status": {"const": status}}},
            "then": {"properties": {"display": {"properties": {"status_text": {"const": text}}}}}}


# The status rules of trip.v1.json (Trip.allOf), so the published schema says what the code keeps.
TRIP_RULES = [
    {"if": {"properties": {"status": {"const": "active"}}},
     "then": {"properties": {"display": {"properties": {"status_text": {
         "enum": ["В пути", "Топлива хватает до финиша"]}}}}}},
    *[_text_if(s, t) for s, t in STATUS_TEXT.items()],
    {"if": {"properties": {"status": {"const": "active"}, "selected_station_id": {"type": "null"}},
            "required": ["status", "selected_station_id"]},
     "then": {"properties": {"display": {"properties": {"status_text": {"const": "Топлива хватает до финиша"}}}}}},
    {"if": {"properties": {"status": {"const": "active"}, "selected_station_id": {"type": "string"}},
            "required": ["status", "selected_station_id"]},
     "then": {"properties": {"display": {"properties": {"status_text": {"const": "В пути"}}}}}},
    {"if": {"properties": {"status": {"const": "awaiting_selection"}}, "required": ["status"]},
     "then": {"properties": {"selected_station_id": {"type": "null"}}}},
    {"if": {"properties": {"status": {"const": "replanning"}}},
     "then": {"properties": {"pending": {"type": "object"}}},
     "else": {"properties": {"pending": {"type": "null"}}}},
    {"if": {"properties": {"status": {"const": "no_suitable_stations"}}},
     "then": {"properties": {"no_suitable_reason": {"type": "object"}, "candidates": {"maxItems": 0}}},
     "else": {"properties": {"no_suitable_reason": {"type": "null"}}}},
    {"if": {"properties": {"status": {"const": "replan_failed"}}},
     "then": {"properties": {"last_error": {"type": "object"}}},
     "else": {"properties": {"last_error": {"type": "null"}}}},
    {"if": {"properties": {"status": {"const": "awaiting_selection"}}},
     "then": {"properties": {"candidates": {"minItems": 1}}}},
    {"if": {"properties": {"status": {"enum": ["awaiting_selection", "replanning", "replan_failed"]}}},
     "then": {}, "else": {"properties": {"watch_station_id": {"type": "null"}}}},
]


class Trip(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"allOf": TRIP_RULES})
    trip_id: UuidOut
    status: Literal["active", "replanning", "awaiting_selection", "no_suitable_stations",
                    "replan_failed", "off_route", "completed"]
    route_version: Annotated[int, Field(ge=1, description="Версия маршрута.")]
    selected_station_id: StationId | None
    missed_station_id: StationId | None
    watch_station_id: StationId | None
    plan_id: UuidOut | None
    applied_event_id: UuidOut | None
    position_result: Literal["accepted", "noise", "duplicate"] = None
    miss_counter: Annotated[int, Field(ge=0)] = None
    last_position: LastPosition | None
    fuel_estimate_l: Annotated[float, Field(ge=0)]
    pending: Pending | None
    no_suitable_reason: NoSuitableReason | None
    candidates: list[TripCandidate]
    last_error: LastError | None
    display: TripDisplay


TRIP_RESPONSES = {"model": Trip, "description": "Поездка."}

# --- loading a plan into a trip -------------------------------------------------------------------


def _bad_plan(reason: str) -> ProblemError:
    log.error("planner_error", extra={"code": "planner_error", "reason": reason})
    return ProblemError(502, "planner_error", "Планировщик ответил в неожиданном формате.")


def _candidate_view(c: dict, offset: float, display: dict | None = None) -> dict:
    disp = display or {}
    hours_text = c.get("hours_text") or disp.get("hours") or (
        "график неизвестен" if c["hours_status"] == "unknown" else "открыто")
    detour = float(c["detour_s"])
    return {
        "rank": c["rank"], "station_id": c["station_id"], "name": c["name"],
        "offset_along_route_m": float(offset),
        "location": {"lat": float(c["location"]["lat"]), "lon": float(c["location"]["lon"])},
        "distance_to_station_m": float(c["distance_to_station_m"]), "arrival_at": c["arrival_at"],
        "timezone": c["timezone"], "hours_status": c["hours_status"], "hours_text": hours_text,
        "fuel_at_arrival_l": float(c["fuel_at_arrival_l"]), "detour_s": detour,
        "warnings": list(c["warnings"]), "explanation": c["explanation"],
        "display": {
            "distance": disp.get("distance") or f"{_half_up(float(c['distance_to_station_m']) / 1000, '0.1')} км",
            "fuel_at_arrival": disp.get("fuel_at_arrival") or f"≈{_half_up(float(c['fuel_at_arrival_l']), '0.1')} л",
            "detour": disp.get("detour") or f"{'+' if detour >= 0 else '−'}{_half_up(abs(detour) / 60, '1')} мин",
            "arrival_local": disp.get("arrival_local") or c["arrival_at"][11:16],
            "hours": disp.get("hours") or hours_text},
    }


def plan_state(plan: dict, selected: str | None) -> dict:
    """InternalPlan (GET /internal/v1/plans/{id}) → trip columns for route_version 1 or a new
    plan chosen after off_route. Raises 502 for an answer that is not a usable plan."""
    try:
        coords = plan["route"]["geometry"]["coordinates"]
        geo.Line(coords)
        cons = plan["constraints"]
        constraints = {k: cons[k] for k in ("fuel_type", "tank_l", "consumption_l_per_100km",
                                             "reserve_l", "max_detour_min", "timezone")}
        stations = [{"station_id": c["station_id"], "offset_m": float(c["offset_along_route_m"]),
                     "candidate": True, "location": [float(c["location"]["lat"]), float(c["location"]["lon"])]}
                    for c in plan["candidates"]]
        stations += [{"station_id": e["station_id"], "offset_m": float(e["offset_along_route_m"]),
                      "candidate": False,
                      "location": [float(e["location"]["lat"]), float(e["location"]["lon"])]
                      if isinstance(e.get("location"), dict) else None}
                     for e in plan["excluded"]]
        candidates = [_candidate_view(c, c["offset_along_route_m"], c.get("display")) for c in plan["candidates"]]
        state = {
            "plan_id": plan["plan_id"], "plan_status": plan["status"],
            "route": {"coordinates": coords, "distance_m": float(plan["route"]["distance_m"])},
            "stations": stations, "candidates": candidates, "constraints": constraints,
            "destination": {"lat": float(plan["destination"]["lat"]), "lon": float(plan["destination"]["lon"])},
            "fuel_base_l": float(plan["fuel"]["fuel_l"]),
            "no_suitable_reason": plan.get("reason") if plan["status"] == "no_suitable_stations" else None,
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise _bad_plan(f"plan_body:{type(exc).__name__}")
    if state["plan_status"] not in ("reachable_without_stop", "stop_required", "no_suitable_stations"):
        raise _bad_plan("plan_status")
    ids = {c["station_id"] for c in candidates}
    if selected is not None and selected not in ids:
        raise ProblemError(422, "validation_failed", "Станции нет среди вариантов плана.",
                           errors=[{"field": "station_id", "code": "not_in_candidates"}])
    return state


def status_for_plan(plan_status: str, selected: str | None, stations, along: float) -> tuple[str, str | None]:
    """One rule for POST /v1/trips and for PlanReady (rest.md, trip): → (status, watch)."""
    if plan_status == "no_suitable_stations":
        return "no_suitable_stations", None
    if selected is not None:
        return "active", None
    if plan_status == "reachable_without_stop":
        return "active", None
    return "awaiting_selection", rules.next_watch(_stations(stations), along, set())


# --- view -------------------------------------------------------------------------------------------


def _half_up(value: float, step: str) -> str:
    return str(Decimal(repr(value)).quantize(Decimal(step), rounding=ROUND_HALF_UP))


def _stations(raw) -> tuple[rules.Station, ...]:
    return tuple(rules.Station(s["station_id"], float(s["offset_m"]), bool(s["candidate"]),
                               tuple(s["location"]) if s.get("location") else None) for s in raw)


def _along(row: dict) -> float:
    return float(row["last_position"]["along_m"]) if row["last_position"] else float(row["fuel_base_along_m"])


def _fuel(row: dict, along: float | None = None) -> float:
    return rules.fuel_estimate(row["fuel_base_l"], row["fuel_base_along_m"],
                               _along(row) if along is None else along,
                               float(row["constraints"]["consumption_l_per_100km"]))


def view(row: dict, *, position_result: str | None = None) -> dict:
    status = row["status"]
    fuel = _fuel(row)
    manual_here = row["fuel_source"] == "manual" and abs(_along(row) - row["fuel_base_along_m"]) < 1
    display = {"status_text": STATUS_TEXT.get(status) or (
        "В пути" if row["selected_station_id"] else "Топлива хватает до финиша"),
        "fuel_estimate": f"≈{_half_up(fuel, '0.1')} л ({'введено вручную' if manual_here else 'оценка'})"}
    if status == "no_suitable_stations" and row["no_suitable_reason"]:
        display["reason_text"] = row["no_suitable_reason"]["message"]
    show = status == "awaiting_selection" or (status == "active" and not row["selected_station_id"])
    lp = row["last_position"]
    body = {
        "trip_id": str(row["trip_id"]), "status": status, "route_version": row["route_version"],
        "selected_station_id": row["selected_station_id"], "missed_station_id": row["missed_station_id"],
        "watch_station_id": row["watch_station_id"] if status in rules.WATCH_STATUSES else None,
        "plan_id": str(row["plan_id"]) if row["plan_id"] else None,
        "applied_event_id": str(row["applied_event_id"]) if row["applied_event_id"] else None,
        "last_position": None if lp is None else {
            "lat": lp["lat"], "lon": lp["lon"], "along_m": lp["along_m"],
            "cross_track_m": lp["cross_track_m"], "recorded_at": lp["recorded_at"]},
        "fuel_estimate_l": fuel,
        "pending": None if status != "replanning" else {
            "route_version": row["route_version"],
            "since": row["pending_since"].astimezone(ZoneInfo(TRIP_TZ)).isoformat(timespec="seconds"),
            "event_id": str(row["pending_event_id"]),
            "behind_station_ids": list(row["behind_station_ids"])},
        "no_suitable_reason": row["no_suitable_reason"] if status == "no_suitable_stations" else None,
        "candidates": row["candidates"] if show else [],
        "last_error": row["last_error"] if status == "replan_failed" else None,
        "display": display,
    }
    if position_result is not None:
        body["position_result"] = position_result
        body["miss_counter"] = row["miss_counter"]
    return body


# --- database ---------------------------------------------------------------------------------------

COLUMNS = ("trip_id, owner_sub, status, route_version, plan_id, plan_status, selected_station_id,"
           " missed_station_id, watch_station_id, applied_event_id, route, stations, candidates,"
           " constraints, destination, fuel_base_l, fuel_base_along_m, fuel_source, last_position,"
           " miss_counter, off_counter, visited_station_id, behind_station_ids, pending_since,"
           " pending_event_id, no_suitable_reason, last_error, fuel_manual_at")
JSON_COLUMNS = {"route", "stations", "candidates", "constraints", "destination", "last_position",
                "behind_station_ids", "no_suitable_reason", "last_error"}


def _db():
    return app.state.db


def _select(conn, trip_id: str, owner: str | None, *, lock: bool) -> dict:
    if not UUID_RE.fullmatch(trip_id):
        raise ProblemError(404, "trip_not_found", "Поездка не найдена.")
    row = conn.cursor(row_factory=dict_row).execute(
        f"SELECT {COLUMNS} FROM trips WHERE trip_id = %s" + (" FOR UPDATE" if lock else ""),
        (trip_id,)).fetchone()
    if row is None:
        raise ProblemError(404, "trip_not_found", "Поездка не найдена.")
    if owner is not None and row["owner_sub"] != owner:
        log.warning("owner_mismatch", extra={"code": "owner_mismatch", "trip_id": trip_id})
        raise ProblemError(404, "trip_not_found", "Поездка не найдена.")
    return row


def _update(conn, trip_id: str, changes: dict, where: str = "", params: tuple = ()) -> int:
    sets = ", ".join(f"{k} = %s" for k in changes) + ", updated_at = now()"
    values = tuple(Jsonb(v) if k in JSON_COLUMNS and v is not None else v for k, v in changes.items())
    cur = conn.execute(f"UPDATE trips SET {sets} WHERE trip_id = %s{where}", values + (trip_id,) + params)
    return cur.rowcount


def _outbox(conn, event: dict) -> None:
    conn.execute(
        "INSERT INTO outbox (event_id, event_type, routing_key, trip_id, route_version, request_id, body)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (event["event_id"], event["event_type"], STOP_MISSED_KEY, event["trip_id"],
         event["route_version"], event["request_id"], Jsonb(event)))


def _rid() -> str:
    rid = request_id_var.get()
    return rid if UUID_RE.fullmatch(rid or "") else str(uuid.uuid4())


async def _db_run(fn):
    return await run_in_threadpool(_db().run, fn)


def _nudge() -> None:
    if bg.relay is not None:
        bg.relay.nudge()


def _begin_replan(conn, row: dict, *, trigger: str, missed: str | None, position: dict,
                  fuel_l: float, fuel_source: str, behind: list[str], watch: str | None,
                  extra: dict) -> dict:
    """ONE transaction (the caller's): route_version + 1, replanning, pending_since = now(),
    StopMissed.v1 into the outbox. Returns the changed row."""
    version = row["route_version"] + 1
    now = datetime.now(ZoneInfo(TRIP_TZ))
    event = events.stop_missed(
        trip_id=str(row["trip_id"]), route_version=version, request_id=_rid(),
        owner_sub=row["owner_sub"], trigger=trigger, missed_station_id=missed,
        source_plan_id=str(row["plan_id"]), behind_station_ids=behind, position=position,
        fuel_l=fuel_l, fuel_source=fuel_source, destination=row["destination"],
        remaining_m=float(row["route"]["distance_m"]) - float(position["along_m"]),
        constraints=row["constraints"], now=now)
    changes = {**extra, "route_version": version, "status": "replanning", "pending_since": now,
               "pending_event_id": event["event_id"], "selected_station_id": None,
               "missed_station_id": missed if missed is not None else row["missed_station_id"],
               "watch_station_id": watch, "behind_station_ids": behind, "last_error": None,
               "no_suitable_reason": None, "miss_counter": 0}
    _update(conn, str(row["trip_id"]), changes)
    _outbox(conn, event)
    log.info(f"stop_missed trigger={trigger} missed={missed} behind={len(behind)}",
             extra={"trip_id": str(row["trip_id"]), "event_id": event["event_id"],
                    "route_version": version, "code": trigger})
    return {**row, **changes}


# --- operations -----------------------------------------------------------------------------------

TripPath = Annotated[str, WithJsonSchema(UUID_SCHEMA), Field(description="Поездка.")]


@app.post("/v1/trips", status_code=201, response_model=Trip, response_model_exclude_unset=True,
          tags=["trip"], summary="Создать поездку из плана",
          responses={201: {"description": "Создана."},
                     **problem_responses(400, 401, 404, 422, 502, 503, 504)})
async def create_trip(body: TripIn, request: Request, who: Principal = Depends(user_principal)):
    plan = await deps.internal_plan(body.plan_id, who.sub, _rid())
    state = plan_state(plan, body.selected_station_id)
    if state["plan_status"] == "no_suitable_stations" and body.selected_station_id:
        raise ProblemError(422, "validation_failed", "В плане нет вариантов для выбора.")
    status, watch = status_for_plan(state["plan_status"], body.selected_station_id, state["stations"], 0.0)
    trip_id = str(uuid.uuid4())
    row = {**state, "trip_id": trip_id, "owner_sub": who.sub, "status": status, "route_version": 1,
           "selected_station_id": body.selected_station_id, "missed_station_id": None,
           "watch_station_id": watch, "applied_event_id": None, "fuel_base_along_m": 0.0,
           "fuel_source": "estimated", "last_position": None, "miss_counter": 0, "off_counter": 0,
           "visited_station_id": None, "behind_station_ids": [], "pending_since": None,
           "pending_event_id": None, "last_error": None, "fuel_manual_at": None}

    def insert(conn):
        cols = [c.strip() for c in COLUMNS.split(",")]
        conn.execute(f"INSERT INTO trips ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                     tuple(Jsonb(row[c]) if c in JSON_COLUMNS and row[c] is not None else row[c]
                           for c in cols))

    await _db_run(insert)
    log.info(f"trip_created status={status} plan_id={state['plan_id']} selected={body.selected_station_id}",
             extra={"trip_id": trip_id, "route_version": 1, "code": status})
    return view(row)


@app.get("/v1/trips/{trip_id}", response_model=Trip, response_model_exclude_unset=True, tags=["trip"],
         summary="Поездка владельца: ожидание, успех или ошибка пересчёта",
         responses={200: {"description": "Поездка."}, **problem_responses(401, 404, 503)})
async def get_trip(trip_id: TripPath, request: Request, who: Principal = Depends(user_principal)):
    return view(await _db_run(lambda conn: _select(conn, trip_id, who.sub, lock=False)))


@app.put("/v1/trips/{trip_id}/selected-stop", response_model=Trip, response_model_exclude_unset=True,
         tags=["trip"], summary="Выбрать АЗС; из off_route — с новым планом",
         responses={200: {"description": "Выбрано."},
                    **problem_responses(400, 401, 404, 409, 422, 502, 503, 504)})
async def select_stop(trip_id: TripPath, body: SelectIn, request: Request,
                      who: Principal = Depends(user_principal)):
    current = await _db_run(lambda conn: _select(conn, trip_id, who.sub, lock=False))
    _check_version(current, body.expected_route_version)
    plan_state_new = None
    if current["status"] == "off_route":
        if body.plan_id is None:
            raise ProblemError(422, "validation_failed",
                               "После отклонения нужен новый план от текущей позиции (plan_id).",
                               errors=[{"field": "plan_id", "code": "required_after_off_route"}])
        if body.plan_id == str(current["plan_id"]):
            raise ProblemError(422, "validation_failed",
                               "Нужен новый план от текущей позиции, а не прежний (rest.md).",
                               errors=[{"field": "plan_id", "code": "not_a_new_plan"}])
        plan_state_new = plan_state(await deps.internal_plan(body.plan_id, who.sub, _rid()), body.station_id)
        if plan_state_new["plan_status"] == "no_suitable_stations":
            raise ProblemError(422, "validation_failed", "В новом плане нет вариантов для выбора.")
        _check_plan_start(current, plan_state_new)
        _check_same_destination(current, plan_state_new)

    def work(conn):
        row = _select(conn, trip_id, who.sub, lock=True)
        _check_version(row, body.expected_route_version)
        if row["status"] in ("awaiting_selection", "active"):
            if body.plan_id is not None and body.plan_id != str(row["plan_id"]):
                raise ProblemError(409, "invalid_state",
                                   "Новый план можно применить только после отклонения от маршрута.")
            if body.station_id not in {c["station_id"] for c in row["candidates"]}:
                raise ProblemError(422, "validation_failed", "Станции нет среди вариантов плана.",
                                   errors=[{"field": "station_id", "code": "not_in_candidates"}])
            if not _reaches(row, body.station_id, _along(row)):
                raise ProblemError(422, "validation_failed",
                                   "С текущим остатком до этой АЗС не доехать с резервом. Дождитесь пересчёта.",
                                   errors=[{"field": "station_id", "code": "beyond_range"}])
            changes = {"status": "active", "selected_station_id": body.station_id,
                       "watch_station_id": None, "miss_counter": 0, "visited_station_id": None}
        elif row["status"] == "off_route" and plan_state_new is not None:
            line = geo.Line(plan_state_new["route"]["coordinates"])
            est = _fuel(row)  # the trip's own estimate now, with the latest manual correction
            if abs(plan_state_new["fuel_base_l"] - est) > PLAN_FUEL_MATCH_L:
                # the plan was asked with other litres (a correction came after it, review D8):
                # its stations, arrivals and reasons are for a different tank
                log.warning(f"plan_fuel_outdated plan_l={plan_state_new['fuel_base_l']} trip_l={est}",
                            extra={"trip_id": trip_id, "code": "plan_fuel_outdated"})
                raise ProblemError(422, "validation_failed",
                                   f"План посчитан для другого остатка, сейчас ≈{_half_up(est, '0.1')} л. "
                                   "Запросите новый план от текущей позиции.",
                                   errors=[{"field": "plan_id", "code": "plan_fuel_outdated"}])
            lp = row["last_position"]
            if lp:
                p = line.project(lp["lat"], lp["lon"])
                lp = {**lp, "along_m": p.along_m, "cross_track_m": p.cross_track_m}
            along_new = lp["along_m"] if lp else 0.0
            probe = {**row, **{k: plan_state_new[k] for k in ("candidates", "constraints")},
                     "fuel_base_l": est, "fuel_base_along_m": along_new}
            if not _reaches(probe, body.station_id, along_new):
                raise ProblemError(422, "validation_failed",
                                   "С текущим остатком до этой АЗС не доехать с резервом.",
                                   errors=[{"field": "station_id", "code": "beyond_range"}])
            # the destination is the trip's own and is never replaced by a plan (review D7)
            # the fuel base is the trip's estimate (it matched the plan within PLAN_FUEL_MATCH_L),
            # so a manual value is never replaced by the plan's number (review D8)
            changes = {**{k: plan_state_new[k] for k in ("plan_id", "plan_status", "route", "stations",
                                                          "candidates", "constraints")},
                       "route_version": row["route_version"] + 1, "status": "active",
                       "selected_station_id": body.station_id, "watch_station_id": None,
                       "fuel_base_l": est, "fuel_base_along_m": along_new, "fuel_source": row["fuel_source"],
                       "last_position": lp, "miss_counter": 0, "off_counter": 0,
                       "visited_station_id": None, "behind_station_ids": [], "last_error": None,
                       "no_suitable_reason": None}
        else:
            raise ProblemError(409, "invalid_state", "В текущем статусе поездки выбрать АЗС нельзя.")
        _update(conn, trip_id, changes)
        return {**row, **changes}

    row = await _db_run(work)
    log.info(f"stop_selected station={body.station_id}",
             extra={"trip_id": trip_id, "route_version": row["route_version"], "code": "selected"})
    return view(row)


NEW_PLAN_MAX_START_M = 1000.0  # = ROUTING_MAX_SNAP_M: a plan from here starts within the snap


def _check_plan_start(row: dict, state: dict) -> None:
    """After off_route the plan must start where the driver is (review D3): an older plan of the
    same driver from the original start would bring back the old route and the old litres."""
    lp = row["last_position"]
    if lp is None:
        return
    lon, lat = state["route"]["coordinates"][0]
    gap = geo.distance_m((float(lat), float(lon)), (lp["lat"], lp["lon"]))
    if gap > NEW_PLAN_MAX_START_M:
        log.warning(f"plan_not_from_current_position gap_m={round(gap)}",
                    extra={"trip_id": str(row["trip_id"]), "code": "not_from_current_position"})
        raise ProblemError(422, "validation_failed",
                           "План построен не от текущей позиции. Запросите новый план от того места, где вы сейчас.",
                           errors=[{"field": "plan_id", "code": "not_from_current_position"}])


MANUAL_REPLAN_STATUSES = ("replanning", "awaiting_selection", "active", "replan_failed", "no_suitable_stations")


def _reaches(row: dict, station_id: str, along: float) -> bool:
    """Does the CURRENT estimate reach the candidate with the reserve left? The candidate's
    distance_to_station_m is counted from the start of the current route, along_m on the same
    route, so the road still ahead is distance_to − along (a passed station needs nothing)."""
    c = next((c for c in row["candidates"] if c["station_id"] == station_id), None)
    if c is None:
        return False
    cons = float(row["constraints"]["consumption_l_per_100km"])
    ahead = max(0.0, float(c["distance_to_station_m"]) - along)
    left = float(row["fuel_base_l"]) - (along - float(row["fuel_base_along_m"])) * cons / 100_000 - ahead * cons / 100_000
    return left >= float(row["constraints"]["reserve_l"]) - 1e-9


def _needs_replan_after_manual(row: dict, along: float) -> bool:
    """A manual correction changes the litres every recommendation was computed with (reviews
    D1, D5). The list on the screen (awaiting_selection, active without a selection, an answer
    still pending, replan_failed, no_suitable_stations) is then recalculated from here. With a
    selected station (active, list not shown) the trip goes on while that station is still
    reachable with the new litres; otherwise it is recalculated too. off_route waits for the
    driver's new plan (rest.md)."""
    if row["status"] not in MANUAL_REPLAN_STATUSES:
        return False
    if row["status"] == "active" and row["selected_station_id"]:
        return not _reaches(row, row["selected_station_id"], along)
    return True


SAME_DESTINATION_M = 50.0
PLAN_FUEL_MATCH_L = 0.1  # ≈ 1.4 km at 7 l/100 km: the plan was asked with the trip's current litres


def _check_same_destination(row: dict, state: dict) -> None:
    """rest.md: after off_route the new plan goes from the current position to the SAME finish."""
    gap = geo.distance_m((state["destination"]["lat"], state["destination"]["lon"]),
                         (float(row["destination"]["lat"]), float(row["destination"]["lon"])))
    if gap > SAME_DESTINATION_M:
        log.warning(f"plan_other_destination gap_m={round(gap)}",
                    extra={"trip_id": str(row["trip_id"]), "code": "other_destination"})
        raise ProblemError(422, "validation_failed",
                           "План ведёт к другому финишу. Нужен план до прежнего финиша поездки.",
                           errors=[{"field": "plan_id", "code": "other_destination"}])


def _manual_replan(conn, row: dict, changes: dict, along: float, accuracy: float = 0.0) -> dict:
    """The driver corrected the fuel (reviews D1, D5): the recommendations were computed for
    other litres (a pending snapshot or an applied plan), so the trip starts a new version from
    here with the new litres (fuel.source = manual); a late answer of an older version is then
    stale and is not applied. No contract change:
    StopMissed.v1 already carries fuel.source; the trigger stays stop_missed for the missed
    station that started the recalculation (manual_retry when none was missed)."""
    lp = row["last_position"] or {"lat": row["route"]["coordinates"][0][1],
                                  "lon": row["route"]["coordinates"][0][0], "along_m": 0.0,
                                  "recorded_at": datetime.now(ZoneInfo(TRIP_TZ)).isoformat(timespec="seconds")}
    snap = {"lat": lp["lat"], "lon": lp["lon"], "accuracy_m": accuracy, "recorded_at": lp["recorded_at"],
            "along_m": along}
    stations = _stations(row["stations"])
    gone = rules.behind(stations, along)
    missed = row["missed_station_id"]
    watch = rules.next_watch(stations, along, set(gone) | ({missed} if missed else set()))
    log.info("fuel_corrected_while_waiting: the pending snapshot is obsolete",
             extra={"trip_id": str(row["trip_id"]), "route_version": row["route_version"], "code": "manual_fuel"})
    return _begin_replan(conn, row, trigger="stop_missed" if missed else "manual_retry", missed=missed,
                         position=snap, fuel_l=_fuel(row, along), fuel_source="manual",
                         behind=gone, watch=watch, extra=changes)


def _check_version(row: dict, expected: int) -> None:
    if row["route_version"] != expected:
        raise ProblemError(409, "version_conflict",
                           f"Версия маршрута изменилась: сейчас {row['route_version']}. Обновите поездку.")


@app.post("/v1/trips/{trip_id}/positions", response_model=Trip, response_model_exclude_unset=True,
          tags=["trip"], summary="GPS-точка: шум, пропуск, отклонение, остаток",
          responses={200: {"description": "Точка учтена."},
                     202: {"description": "Точка учтена, начат пересчёт.", "model": Trip},
                     **problem_responses(400, 401, 404, 409, 422, 503)})
async def post_position(trip_id: TripPath, body: PositionIn, request: Request,
                        who: Principal = Depends(user_principal)):
    point = rules.Point(float(body.lat), float(body.lon), float(body.accuracy_m),
                        datetime.fromisoformat(body.recorded_at))

    def work(conn):
        row = _select(conn, trip_id, who.sub, lock=True)
        if row["status"] == "completed":
            raise ProblemError(409, "invalid_state", "Поездка завершена.")
        seen = conn.execute("SELECT response_status, response, request_id, route_version FROM positions"
                            " WHERE trip_id = %s AND seq = %s", (trip_id, body.seq)).fetchone()
        if seen is not None and seen[1] is None:
            # stored before migration 0002 (d8e395c): no saved answer. Nothing is written again;
            # the status is recovered from the trip's own outbox — the point that started a
            # recalculation wrote StopMissed v+1 with its request_id in the same transaction
            # (review D6). The body is the trip as it is now, marked duplicate.
            started = conn.execute(
                "SELECT 1 FROM outbox WHERE trip_id = %s AND request_id = %s AND route_version = %s",
                (trip_id, seen[2], seen[3] + 1)).fetchone() is not None
            log.info(f"position_duplicate seq={body.seq} legacy=true", extra={"trip_id": trip_id, "code": "duplicate"})
            answer = Trip.model_validate(view(row, position_result="duplicate")).model_dump(mode="json", exclude_unset=True)
            return (202 if started else 200), answer, False
        if seen is not None:
            # rest.md: a repeated seq returns the earlier result and changes nothing — the
            # stored answer (202 and counter 2 for the point that started a recalculation),
            # marked position_result=duplicate so the client knows it is a repeat (review D4)
            log.info(f"position_duplicate seq={body.seq}", extra={"trip_id": trip_id, "code": "duplicate"})
            return seen[0], {**seen[1], "position_result": "duplicate"}, False
        new_row, result, replan = process(conn, row)
        answer = Trip.model_validate(view(new_row, position_result=result)).model_dump(mode="json", exclude_unset=True)
        status = 202 if replan else 200
        conn.execute("UPDATE positions SET response_status = %s, response = %s WHERE trip_id = %s AND seq = %s",
                     (status, Jsonb(answer), trip_id, body.seq))
        return status, answer, replan

    def process(conn, row):
        manual = body.fuel_l_manual
        if manual is not None and manual > Decimal(repr(float(row["constraints"]["tank_l"]))):
            raise ProblemError(422, "validation_failed", "Остаток больше объёма бака.",
                               errors=[{"field": "fuel_l_manual", "code": "exceeds_tank"}])
        lp = row["last_position"]
        last = None if lp is None else rules.Last(lp["lat"], lp["lon"], datetime.fromisoformat(lp["recorded_at"]),
                                                   float(lp["along_m"]))
        if manual is not None and ((last is not None and point.recorded_at <= last.recorded_at)
                                   or (row["fuel_manual_at"] is not None and point.recorded_at <= row["fuel_manual_at"])):
            # a correction from an older moment (a late delivery) must not override what the
            # driver typed later (review D9): kept in positions, not applied
            log.info(f"manual_fuel_outdated seq={body.seq}", extra={"trip_id": trip_id, "code": "manual_fuel_outdated"})
            manual = None
        state = rules.State(status=row["status"], stations=_stations(row["stations"]),
                            selected_station_id=row["selected_station_id"],
                            watch_station_id=row["watch_station_id"], miss_counter=row["miss_counter"],
                            off_counter=row["off_counter"], visited_station_id=row["visited_station_id"],
                            last=last, behind_station_ids=tuple(row["behind_station_ids"]))
        st = rules.step(state, point, geo.Line(row["route"]["coordinates"]))
        conn.execute(
            "INSERT INTO positions (trip_id, seq, lat, lon, accuracy_m, recorded_at, result, noise_reason,"
            " along_m, cross_track_m, fuel_l_manual, route_version, request_id)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (trip_id, body.seq, point.lat, point.lon, point.accuracy_m, point.recorded_at, st.result,
             st.noise_reason, st.along_m, st.cross_track_m,
             float(body.fuel_l_manual) if body.fuel_l_manual is not None else None,  # the journal keeps what was sent
             row["route_version"], _rid()))
        changes: dict = {}
        if manual is not None:
            base_along = st.along_m if st.result == "accepted" else _along(row)
            changes.update(fuel_base_l=float(manual), fuel_base_along_m=base_along,
                           fuel_source="manual", fuel_manual_at=point.recorded_at)
        if st.result == "noise":
            log.info(f"position_noise seq={body.seq} reason={st.noise_reason}",
                     extra={"trip_id": trip_id, "route_version": row["route_version"],
                            "reason": st.noise_reason})
            row = {**row, **changes}
            if manual is not None and _needs_replan_after_manual(row, _along(row)):
                return _manual_replan(conn, row, changes, _along(row)), "noise", True
            if changes:
                _update(conn, trip_id, changes)
            return row, "noise", False
        n = st.state
        if manual is None and row["fuel_manual_at"] is not None and point.recorded_at <= row["fuel_manual_at"] \
                and st.along_m > float(row["fuel_base_along_m"]):
            # One chronology for fuel and position (review D11): this valid point is older than
            # the manual value, so what was driven up to it is already inside those litres. The
            # base moves to this place instead of burning the same metres twice.
            changes.update(fuel_base_along_m=st.along_m)
        position = {"lat": point.lat, "lon": point.lon, "along_m": st.along_m,
                    "cross_track_m": st.cross_track_m, "recorded_at": body.recorded_at}
        changes.update(last_position=position, miss_counter=n.miss_counter, off_counter=n.off_counter,
                       visited_station_id=n.visited_station_id)
        row = {**row, **changes}
        if st.trigger == "off_route":
            # also from replanning: the pending version is abandoned (its late PlanReady is
            # then stale), the driver asks for a new plan from where they are
            changes.update(status="off_route", watch_station_id=None, pending_since=None,
                           pending_event_id=None)
            _update(conn, trip_id, changes)
            log.warning(f"off_route seq={body.seq} cross_track_m={round(st.cross_track_m)}",
                        extra={"trip_id": trip_id, "route_version": row["route_version"], "code": "off_route"})
            return {**row, **changes}, "accepted", False
        if st.trigger == "miss":
            fuel = _fuel(row, st.along_m)
            snap = {"lat": point.lat, "lon": point.lon, "accuracy_m": point.accuracy_m,
                    "recorded_at": body.recorded_at, "along_m": st.along_m}
            new = _begin_replan(conn, row, trigger="stop_missed", missed=st.missed_station_id,
                                position=snap, fuel_l=fuel,
                                fuel_source="manual" if manual is not None else "estimated",
                                behind=list(st.behind_station_ids), watch=st.next_watch_station_id,
                                extra=changes)
            # the answer to the point that caused the miss shows its own counter (2), as in
            # contracts/examples/trips-positions-post-p3.json; the stored counter is reset
            return {**new, "miss_counter": rules.MISS_POINTS}, "accepted", True
        if manual is not None and _needs_replan_after_manual(row, st.along_m):
            return _manual_replan(conn, row, changes, st.along_m, accuracy=point.accuracy_m), "accepted", True
        _update(conn, trip_id, changes)
        return row, "accepted", False

    status, answer, replan = await _db_run(work)
    if replan:
        _nudge()
    return JSONResponse(answer, status_code=status)


@app.post("/v1/trips/{trip_id}/replan", status_code=202, response_model=Trip,
          response_model_exclude_unset=True, tags=["trip"],
          summary="Повторить пересчёт из replan_failed или no_suitable_stations",
          responses={202: {"description": "Пересчёт запрошен."},
                     **problem_responses(400, 401, 404, 409, 503)})
async def replan(trip_id: TripPath, body: ReplanIn, request: Request,
                 who: Principal = Depends(user_principal)):
    def work(conn):
        row = _select(conn, trip_id, who.sub, lock=True)
        _check_version(row, body.expected_route_version)
        if row["status"] not in ("replan_failed", "no_suitable_stations"):
            raise ProblemError(409, "invalid_state",
                               "Повтор пересчёта возможен только после ошибки или если подходящих АЗС нет.")
        lp = row["last_position"]
        if lp is None:
            lat, lon = row["route"]["coordinates"][0][1], row["route"]["coordinates"][0][0]
            lp = {"lat": lat, "lon": lon, "along_m": 0.0, "cross_track_m": 0.0,
                  "recorded_at": datetime.now(ZoneInfo(TRIP_TZ)).isoformat(timespec="seconds")}
        pos = {"lat": lp["lat"], "lon": lp["lon"], "accuracy_m": 0.0, "recorded_at": lp["recorded_at"],
               "along_m": float(lp["along_m"])}
        gone = rules.behind(_stations(row["stations"]), pos["along_m"])
        watch = rules.next_watch(_stations(row["stations"]), pos["along_m"], set(gone))
        return _begin_replan(conn, row, trigger="manual_retry", missed=None, position=pos,
                             fuel_l=_fuel(row), fuel_source="estimated", behind=gone, watch=watch,
                             extra={})

    row = await _db_run(work)
    _nudge()
    return view(row)


# --- PlanReady.v1 consumer -----------------------------------------------------------------------------

def apply_plan_ready(conn, ev: events.PlanReadyIn) -> str:
    """Inbox + conditional UPDATE + plan_applications in the caller's ONE transaction."""
    fresh = conn.execute(
        "INSERT INTO inbox (event_id, event_type, trip_id, route_version, outcome)"
        " VALUES (%s, %s, %s, %s, 'applied') ON CONFLICT (event_id) DO NOTHING RETURNING event_id",
        (ev.event_id, ev.event_type, ev.trip_id, ev.route_version)).fetchone()
    if fresh is None:
        return "duplicate_plan_ready"  # this very event_id was handled before
    row = conn.cursor(row_factory=dict_row).execute(
        f"SELECT {COLUMNS} FROM trips WHERE trip_id = %s FOR UPDATE", (ev.trip_id,)).fetchone()
    if row is None:
        conn.execute("UPDATE inbox SET outcome = 'unknown_trip' WHERE event_id = %s", (ev.event_id,))
        return "unknown_trip"
    changes: dict = {"applied_event_id": ev.event_id, "pending_since": None, "pending_event_id": None}
    if ev.status == "failed":
        changes.update(status="replan_failed", last_error={"code": ev.reason.code, "message": ev.reason.message})
    else:
        r = ev.result
        coords = geo.decode_polyline(r.route.geometry_polyline)
        line = geo.Line(coords)
        stations = [{"station_id": c.station_id, "offset_m": c.offset_along_route_m, "candidate": True,
                     "location": [c.location.lat, c.location.lon]} for c in r.candidates]
        stations += [{"station_id": e.station_id, "offset_m": e.offset_along_route_m, "candidate": False,
                      "location": None} for e in r.excluded]
        lp = row["last_position"]
        if lp:
            p = line.project(lp["lat"], lp["lon"])
            lp = {**lp, "along_m": p.along_m, "cross_track_m": p.cross_track_m}
        along = lp["along_m"] if lp else 0.0
        # The fuel base moves to the new route as it is NOW (reviews D2, D11): the trip's own
        # estimate at its last accepted point — every manual value, every metre driven since the
        # snapshot and every move of the base by a late valid point are already in it — placed
        # at that point's projection on the new route. At the moment of the snapshot this equals
        # result.fuel_l (rest.md); rebuilding it from the snapshot would burn again what the
        # D11 rule had moved, so the moment the answer arrives no longer changes the litres.
        est = _fuel(row)
        moved = abs(_along(row) - float(row["fuel_base_along_m"])) >= 1
        source = "estimated" if moved else row["fuel_source"]
        base_along = along
        status, watch = status_for_plan(r.plan_status, None, stations, along)
        changes.update(
            status=status, plan_id=ev.plan_id, plan_status=r.plan_status, watch_station_id=watch,
            route={"coordinates": coords, "distance_m": r.route.distance_m}, stations=stations,
            candidates=[_candidate_view(c.model_dump(), c.offset_along_route_m) for c in r.candidates],
            fuel_base_l=est, fuel_base_along_m=base_along, fuel_source=source,
            last_position=lp,
            miss_counter=0, off_counter=0, visited_station_id=None, selected_station_id=None,
            behind_station_ids=[], last_error=None,
            no_suitable_reason={"code": ev.reason.code, "message": ev.reason.message}
            if ev.status == "no_suitable_stations" else None)
    updated = _update(conn, ev.trip_id, changes, " AND status = 'replanning' AND route_version = %s",
                      (ev.route_version,))
    if updated == 0:
        outcome = "stale_plan_ready" if row["route_version"] != ev.route_version else "duplicate_plan_ready"
        conn.execute("UPDATE inbox SET outcome = %s WHERE event_id = %s", (outcome, ev.event_id))
        return outcome
    conn.execute("INSERT INTO plan_applications (trip_id, route_version, event_id, plan_id, plan_ready_status)"
                 " VALUES (%s, %s, %s, %s, %s)",
                 (ev.trip_id, ev.route_version, ev.event_id, ev.plan_id, ev.status))
    return "applied"


def on_plan_ready(d: bus.Delivery) -> None:
    try:
        ev = events.PlanReadyIn.model_validate_json(d.body)
    except ValidationError as exc:
        log.error("event_rejected", extra={"code": "schema_violation", "reason": str(exc.errors()[0].get("type")),
                                           "event_id": str(getattr(d.props, "message_id", None))})
        d.reject()
        return
    token = request_id_var.set(ev.request_id)
    ids = {"trip_id": ev.trip_id, "event_id": ev.event_id, "route_version": ev.route_version}
    try:
        outcome = _db().run(lambda conn: apply_plan_ready(conn, ev), timeout_s=5)
    except ProblemError:
        log.error("plan_ready_retry", extra={**ids, "code": "database_unavailable"})
        d.retry(RETRY_DELAY_MS)
        return
    except Exception:  # noqa: BLE001 - never loop on a poisoned message
        log.exception("plan_ready_failed", extra=ids)
        d.reject()
        return
    finally:
        request_id_var.reset(token)
    if outcome == "applied":
        log.info(f"plan_ready_applied status={ev.status} plan_id={ev.plan_id} attempt={ev.attempt}",
                 extra={**ids, "code": "applied", "request_id": ev.request_id})
    else:
        log.warning(f"{outcome} status={ev.status}", extra={**ids, "code": outcome, "request_id": ev.request_id})
    d.ack()


# --- watchdog -------------------------------------------------------------------------------------------

REPLAN_TIMEOUT_ERROR = {"code": "replan_timeout",
                        "message": f"Пересчёт не завершился за {int(REPLAN_TIMEOUT_S)} с. "
                                   "Не удалось рассчитать маршрут."}


def watchdog_once() -> list[tuple]:
    return _db().run(lambda conn: conn.execute(
        "UPDATE trips SET status = 'replan_failed', last_error = %s, pending_since = NULL,"
        " pending_event_id = NULL, updated_at = now()"
        " WHERE status = 'replanning' AND pending_since < now() - make_interval(secs => %s)"
        " RETURNING trip_id, route_version", (Jsonb(REPLAN_TIMEOUT_ERROR), REPLAN_TIMEOUT_S)).fetchall())


def _watchdog() -> None:
    while not bg.stop.wait(WATCHDOG_INTERVAL_S):
        try:
            for trip_id, version in watchdog_once():
                log.warning("replan_timeout", extra={"trip_id": str(trip_id), "route_version": version,
                                                     "code": "replan_timeout"})
        except Exception as exc:  # noqa: BLE001 - DB down: the next round tries again
            log.warning("watchdog_round_failed", extra={"error_type": type(exc).__name__})


# --- background lifecycle (not at import: make contracts imports the module) ------------------------------

_template_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _lifespan(a):
    async with _template_lifespan(a):
        bg.stop.clear()
        bg.relay = bus.OutboxRelay(_db(), RABBITMQ_URL, name="trip-relay")
        bg.consumer = bus.Consumer(RABBITMQ_URL, PLAN_READY_QUEUE, PLAN_READY_KEY, on_plan_ready,
                                   name="trip-consumer")
        bg.relay.start()
        bg.consumer.start()
        threading.Thread(target=_watchdog, name="trip-watchdog", daemon=True).start()
        yield
        bg.stop.set()
        bg.consumer.close()
        bg.relay.close()
        await deps.close()


app.router.lifespan_context = _lifespan

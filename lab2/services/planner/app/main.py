"""planner service (B5, #6): picks fuel stops along the route and explains every decision.

Contract: lab2/contracts/openapi/planner.v1.json, rules in lab2/contracts/rest.md (planner).
Own data: planner_db (plans; B6: plan_requests and the PlanReady outbox). Other services are
reached only through their APIs:

    POST /v1/plans
      1. vehicle  POST /v1/range (2 s)            ║ routing POST /internal/v1/routes (3 s)
         profile or parameters, litres, owner     ║ base road route + geometry
      2. catalog  POST /internal/v1/stations/corridor (2 s), without a fuel filter
      3. fuel filter, then routing POST /internal/v1/detours: ≤ 25 stations per call,
         ≤ 4 calls in parallel (3 s)
      4. app.planning: reachability, detour limit, local opening hours, order, explanations
      5. one INSERT into planner_db; the answer is the stored plan
    Budget 3 + 2 + 3 = 8 s (+ the service token, cached). vehicle is asked once: one
    version of the profile for the whole plan, even if it is edited meanwhile.

Three outcomes are never mixed up (contracts/README.md, section 4): "no suitable stations"
(200, status=no_suitable_stations, reason), "could not calculate" (502/504 problem+json) and
"no road between the points" (422 no_route). Some stations unchecked with at least one
candidate → 200 completeness=partial; with none → 504/502 partial_dependency_*.

Configuration (environment only, no secret is ever logged):
  ROUTING_URL, CATALOG_URL, VEHICLE_URL   base URLs of the dependencies (required)
  AUTH_TOKEN_URL                          service token endpoint of the access component
  PLANNER_CLIENT_ID=svc:planner, PLANNER_CLIENT_SECRET (required)
  ROUTING_TIMEOUT_S=3, CATALOG_TIMEOUT_S=2, VEHICLE_TIMEOUT_S=2, AUTH_TIMEOUT_S=2
  PLANNER_TIMEZONE=Europe/Bucharest       IANA zone of the plan (display, created_at)
  CORRIDOR_LIMIT=200, DETOUR_BATCH_SIZE=25, DETOUR_MAX_BATCHES=4
  RABBITMQ_URL (required), PLANNER_LEASE_S=15, PLANNER_RETRY_DELAYS_S=5,30, PLANNER_BUSY_RETRY_S=5,
  PLANNER_DB_RETRY_S=30, PLANNER_FAULT (test only: crash_after_commit) — B6, see app/replan.py
  plus the template's DATABASE_URL, JWKS_URL, JWT_ISSUER, ON_BEHALF_ALLOWED_CALLERS=svc:trip
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, Request
from fastapi.routing import APIRoute
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPBearer
from psycopg.types.json import Jsonb
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, WithJsonSchema, model_validator
from pydantic_core import PydanticCustomError

from frp_platform.app import create_app
from frp_platform.auth import Principal, bearer, resolve_owner, user_principal
from frp_platform.config import ConfigError, Settings
from frp_platform.errors import ProblemError, problem_responses
from frp_platform.logs import request_id_var
from frp_platform.types import json_number

from . import planning
from .deps import DepConfig, Deps, DepDown, DepTimeout
from .planning import exact

log = logging.getLogger("planner")
settings = Settings.from_env(needs_database=True)


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, "").strip() or default
    if not value:
        raise ConfigError(f"missing required environment variable {name}")
    return value


def _positive(name: str, default: str, kind=float):
    raw = _env(name, default)
    try:
        value = kind(raw)
    except ValueError:
        raise ConfigError(f"environment variable {name} must be a number") from None
    if not value > 0:
        raise ConfigError(f"environment variable {name} must be > 0")
    return value


PLAN_TZ = _env("PLANNER_TIMEZONE", "Europe/Bucharest")
try:
    ZoneInfo(PLAN_TZ)
except (ZoneInfoNotFoundError, ValueError):
    raise ConfigError("environment variable PLANNER_TIMEZONE must be an IANA zone") from None
CORRIDOR_LIMIT = min(200, _positive("CORRIDOR_LIMIT", "200", int))   # catalog: limit ≤ 200
BATCH_SIZE = min(25, _positive("DETOUR_BATCH_SIZE", "25", int))      # routing: ≤ 25 stations
MAX_BATCHES = _positive("DETOUR_MAX_BATCHES", "4", int)
DEFAULT_BUFFER_M = Decimal(2000)
deps = Deps(DepConfig(
    routing_url=_env("ROUTING_URL").rstrip("/"), catalog_url=_env("CATALOG_URL").rstrip("/"),
    vehicle_url=_env("VEHICLE_URL").rstrip("/"), token_url=_env("AUTH_TOKEN_URL"),
    client_id=_env("PLANNER_CLIENT_ID", "svc:planner"), client_secret=_env("PLANNER_CLIENT_SECRET"),
    routing_timeout_s=_positive("ROUTING_TIMEOUT_S", "3"),
    catalog_timeout_s=_positive("CATALOG_TIMEOUT_S", "2"),
    vehicle_timeout_s=_positive("VEHICLE_TIMEOUT_S", "2"),
    auth_timeout_s=_positive("AUTH_TIMEOUT_S", "2")))

# B6 (#7): the recalculation after a missed stop arrives through RabbitMQ (app.replan)
RABBITMQ_URL = _env("RABBITMQ_URL")
LEASE_S = _positive("PLANNER_LEASE_S", "15")
FAULT = os.environ.get("PLANNER_FAULT", "").strip() or None  # test only: crash_after_commit
if FAULT not in (None, "crash_after_commit"):
    raise ConfigError("environment variable PLANNER_FAULT must be empty or crash_after_commit")
try:
    RETRY_DELAYS_MS = [int(float(x) * 1000) for x in _env("PLANNER_RETRY_DELAYS_S", "5,30").split(",")]
except ValueError:
    raise ConfigError("environment variable PLANNER_RETRY_DELAYS_S must be numbers, e.g. 5,30") from None
if len(RETRY_DELAYS_MS) != 2 or min(RETRY_DELAYS_MS) <= 0:
    raise ConfigError("environment variable PLANNER_RETRY_DELAYS_S needs two delays > 0 (after attempt 1 and 2)")
BUSY_RETRY_MS = int(_positive("PLANNER_BUSY_RETRY_S", "5") * 1000)
DB_RETRY_MS = int(_positive("PLANNER_DB_RETRY_S", "30") * 1000)


class _Background:
    loop = None
    relay = None
    consumer = None


bg = _Background()
app = create_app(settings, title="planner · планировщик заправок", not_found_code="plan_not_found",
                 optional_ready_checks={"broker": lambda: bool(bg.consumer and bg.consumer.up)})


# The same rule for every JSON number literal as in vehicle (services/vehicle/app/main.py):
# zero, or 1e-30 ≤ |x| < 1e31 with at most 34 significant digits, decided by the value, not
# the spelling. Anything else is 400 here, before any dependency is called; otherwise vehicle
# would refuse the forwarded number with 400 and the driver would see 502 vehicle_error
# (Codex review of 312faa7, D5: fuel_l = 1e-31).
MAX_EXPONENT, MAX_DIGITS = 30, 34


def _supported(text: str) -> Decimal:
    value = Decimal(text)  # exact; json only hands over valid number literals
    if value != 0:
        # Significant digits without trailing zeros. Not normalize(): it rounds to 28 digits.
        digits = len("".join(map(str, value.as_tuple().digits)).strip("0"))
        if abs(value.adjusted()) > MAX_EXPONENT or digits > MAX_DIGITS:
            # JSONDecodeError → FastAPI json_invalid → 400 bad_request (template rules)
            raise json.JSONDecodeError("number out of the supported range", text, 0)
    return value


def _json_int(text: str) -> int:
    _supported(text)  # checked before int(): no huge int is ever built
    return int(text)


class _ExactJsonRequest(Request):
    """JSON numbers of the request body as Decimal: 285700.0000000001 m stays above 285 700 m."""

    async def json(self):
        if not hasattr(self, "_json"):
            self._json = json.loads(await self.body(), parse_float=_supported,
                                    parse_int=_json_int)
        return self._json


class ExactJsonRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def exact_handler(request: Request):
            return await handler(_ExactJsonRequest(request.scope, request.receive))

        return exact_handler


app.router.route_class = ExactJsonRoute  # routes below; /health and /ready have no body

service_bearer_scheme = HTTPBearer(scheme_name="serviceBearer", auto_error=False,
                                   description="Сервисный JWT (sub = svc:<имя>, aud = internal).")

# --- schemas copied from common.v1.json, so the published OpenAPI equals the contract (K4) ---

UUID_SCHEMA = {"type": "string", "format": "uuid",
               "pattern": "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"}
DATETIME_SCHEMA = {"type": "string", "format": "date-time",
                   "pattern": "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(\\.\\d+)?(Z|[+-]\\d{2}:\\d{2})$",
                   "description": "ISO 8601 со смещением."}
FUEL_INPUT_SCHEMA = {
    "description": "Остаток топлива: ровно один способ ввода.",
    "oneOf": [
        {"type": "object", "additionalProperties": False,
         "properties": {"fuel_l": {"type": "number", "description": "Литры.", "minimum": 0}},
         "required": ["fuel_l"]},
        {"type": "object", "additionalProperties": False,
         "properties": {"fuel_pct": {"type": "number", "description": "Проценты бака 0–100.",
                                     "minimum": 0, "maximum": 100}},
         "required": ["fuel_pct"]},
        {"type": "object", "additionalProperties": False,
         "properties": {"full_tank": {"const": True}}, "required": ["full_tank"]},
    ],
}
UUID_RE = re.compile(UUID_SCHEMA["pattern"])
DATETIME_RE = re.compile(DATETIME_SCHEMA["pattern"])
FuelType = Literal["petrol", "diesel", "lpg", "cng", "electric"]
StationId = Annotated[str, Field(pattern=r"^st-[a-z0-9.-]+$", description="Идентификатор станции каталога.")]


def _uuid_text(value):
    if not isinstance(value, str):
        raise PydanticCustomError("uuid_type", "Input should be a UUID string")
    if not UUID_RE.fullmatch(value):
        raise PydanticCustomError("uuid_parsing", "Input should be a lower-case UUID")
    return value


OFFSET_RE = re.compile(r"([+-])(\d{2}):(\d{2})$")
# Arrival = departure + seconds of the route: the plan must be representable for this long
# after departure (and one day around it, for the conversion to any station zone).
MAX_TRIP = timedelta(days=30)


def _datetime_text(value):
    if not isinstance(value, str):
        raise PydanticCustomError("string_type", "Input should be a string")
    if not DATETIME_RE.fullmatch(value):
        raise PydanticCustomError("datetime_format", "ISO 8601 date-time with an offset")
    offset = OFFSET_RE.search(value)
    # RFC 3339 time-numoffset: hours 00–23, minutes 00–59. Python would read +02:60 as +03:00
    # (Codex review of 312faa7, D3).
    if offset and (int(offset.group(2)) > 23 or int(offset.group(3)) > 59):
        raise PydanticCustomError("datetime_format", "UTC offset hours 00-23, minutes 00-59")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:  # 2026-02-30T10:00:00+02:00 matches the pattern but is no date
        raise PydanticCustomError("datetime_format", "ISO 8601 date-time with an offset")
    try:
        # D4: 9999-12-31T23:59Z + 2 h of driving is past datetime.max: refuse it here (422),
        # not with an OverflowError (500) after the dependencies were asked.
        moment.astimezone(timezone.utc) - timedelta(days=1)
        moment.astimezone(timezone.utc) + MAX_TRIP + timedelta(days=1)
    except OverflowError:
        raise PydanticCustomError("datetime_range", "departure_at is too close to the calendar limits")
    return value


def _json_true(value):
    if not isinstance(value, bool):
        raise PydanticCustomError("bool_type", "Input should be a JSON boolean")
    return value


UuidIn = Annotated[str, BeforeValidator(_uuid_text), WithJsonSchema(UUID_SCHEMA)]
DateTimeIn = Annotated[str, BeforeValidator(_datetime_text), WithJsonSchema(DATETIME_SCHEMA)]
DateTimeOut = Annotated[str, WithJsonSchema(DATETIME_SCHEMA)]

# --- request ------------------------------------------------------------------------------


class PointIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: json_number(ge=-90, le=90, description="Широта WGS 84, градусы.")
    lon: json_number(ge=-180, le=180, description="Долгота WGS 84, градусы.")


class VehicleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fuel_type: FuelType
    tank_l: json_number(gt=0, le=500, description="Литры, объём бака.")
    consumption_l_per_100km: json_number(gt=0, le=100, description="Литры на 100 км.")


class FuelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fuel_l: json_number(ge=0, description="Литры.") = None
    fuel_pct: json_number(ge=0, le=100, description="Проценты бака 0–100.") = None
    full_tank: Annotated[Literal[True], BeforeValidator(_json_true)] = None

    @model_validator(mode="after")
    def exactly_one(self):
        if len(self.model_fields_set) != 1:
            raise PydanticCustomError("fuel_input_conflict",
                                      "Give exactly one of fuel_l, fuel_pct, full_tank")
        return self

    def as_body(self) -> dict:
        name = next(iter(self.model_fields_set))
        return {name: getattr(self, name)}


class PlanIn(BaseModel):
    # Optional fields: default None, but not nullable — an explicit null is a type error.
    model_config = ConfigDict(extra="forbid", json_schema_extra={
        "description": "owner_id запрещён (additionalProperties=false → 400 owner_id_forbidden).",
        "oneOf": [{"required": ["vehicle_id"]}, {"required": ["vehicle"]}]})
    origin: PointIn
    destination: PointIn
    departure_at: DateTimeIn
    vehicle_id: UuidIn = None
    vehicle: VehicleIn = None
    fuel: Annotated[FuelIn, WithJsonSchema(FUEL_INPUT_SCHEMA)]
    reserve_l: json_number(ge=0, description="Литры.")
    max_detour_min: json_number(ge=0, le=120, description="Минуты, ввод водителя.")
    corridor_buffer_m: json_number(ge=100, le=10000, description="Метры, по умолчанию 2000.") = None

    @model_validator(mode="after")
    def profile_or_parameters(self):
        given = {"vehicle_id", "vehicle"} & self.model_fields_set
        if len(given) != 1:
            raise PydanticCustomError("vehicle_input_conflict",
                                      "Give exactly one of vehicle_id or vehicle")
        return self


# --- response models (constraints as in planner.v1.json; make contracts K4 compares) -------

class PointOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: Annotated[float, Field(ge=-90, le=90, description="Широта WGS 84, градусы.")]
    lon: Annotated[float, Field(ge=-180, le=180, description="Долгота WGS 84, градусы.")]


class LineStringOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["LineString"]
    coordinates: Annotated[list[Annotated[list[float], Field(min_length=2, max_length=2)]],
                           Field(min_length=2, description="[[lon, lat], …]")]


Metres = Annotated[float, Field(ge=0, description="Метры.")]
Seconds = Annotated[float, Field(ge=0, description="Секунды.")]


class CandidateDisplay(BaseModel):
    model_config = ConfigDict(extra="forbid")
    distance: str
    fuel_at_arrival: str
    detour: str
    arrival_local: str
    hours: str


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={
        "if": {"properties": {"hours_status": {"const": "unknown"}}},
        "then": {"properties": {"warnings": {"contains": {"const": "hours_unknown"}}}}})
    rank: Annotated[int, Field(ge=1)]
    station_id: StationId
    name: str
    brand: str | None
    location: PointOut
    fuel_types: Annotated[list[FuelType], Field(min_length=1)]
    offset_along_route_m: Metres
    distance_from_line_m: Metres
    distance_to_station_m: Metres
    duration_to_station_s: Seconds
    arrival_at: DateTimeOut
    timezone: Annotated[str, Field(min_length=1)]
    opening_hours: str | None
    hours_status: Literal["open", "unknown"]
    fuel_at_arrival_l: Annotated[float, Field(ge=0)]
    base_duration_s: Seconds
    duration_via_station_s: Seconds
    detour_s: float
    distance_via_station_m: Metres
    after_refuel_reaches_destination: bool
    warnings: list[Literal["hours_unknown", "refuel_not_enough_to_destination"]]
    explanation: Annotated[str, Field(min_length=1)]
    display: CandidateDisplay


class ExcludedDisplay(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"required": []})
    distance: str = None
    fuel_at_arrival: str = None


class Excluded(BaseModel):
    # Only what the decision used is present (a fuel mismatch has no road numbers): the
    # answer is serialised with exclude_unset, absent fields are left out, never null.
    model_config = ConfigDict(extra="forbid")
    station_id: StationId
    name: str = None
    brand: str | None = None
    location: PointOut = None
    fuel_types: Annotated[list[FuelType], Field(min_length=1)] = None
    offset_along_route_m: Metres
    distance_from_line_m: Metres = None
    distance_to_station_m: Metres = None
    duration_to_station_s: Seconds = None
    arrival_at: DateTimeOut = None
    timezone: Annotated[str, Field(min_length=1)] = None
    opening_hours: str | None = None
    hours_status: Literal["open", "closed", "unknown"] = None
    fuel_at_arrival_l: float = None
    base_duration_s: Seconds = None
    duration_via_station_s: Seconds = None
    detour_s: float = None
    distance_via_station_m: Metres = None
    explanation: Annotated[str, Field(min_length=1)]
    reasons: Annotated[list[Literal["fuel_type_mismatch", "below_reserve_at_arrival",
                                    "detour_exceeds_limit", "closed_at_arrival",
                                    "behind_position"]], Field(min_length=1)]
    display: ExcludedDisplay = None


class Reason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: Literal["no_stations_in_corridor", "no_matching_fuel", "all_beyond_range",
                  "all_exceed_detour", "all_closed_at_arrival", "mixed"]
    message: Annotated[str, Field(min_length=1)]


class RouteOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    distance_m: Metres
    duration_s: Seconds
    geometry: LineStringOut = None


class FuelOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fuel_l: Annotated[float, Field(ge=0)]
    reserve_l: Annotated[float, Field(ge=0)]
    range_m: Annotated[float, Field(ge=0)]
    fuel_at_destination_l: float
    estimate: Literal[True]


class PlanDisplay(BaseModel):
    model_config = ConfigDict(extra="forbid")
    range: str
    summary: str


class Constraints(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fuel_type: FuelType
    tank_l: Annotated[float, Field(gt=0)]
    consumption_l_per_100km: Annotated[float, Field(gt=0)]
    reserve_l: Annotated[float, Field(ge=0)]
    max_detour_min: Annotated[float, Field(ge=0, le=120)]
    timezone: Annotated[str, Field(min_length=1)]


PLAN_RULES = [
    {"if": {"properties": {"status": {"const": "no_suitable_stations"}}},
     "then": {"properties": {"reason": {"type": "object"}, "completeness": {"const": "complete"},
                             "candidates": {"maxItems": 0}}},
     "else": {"properties": {"reason": {"type": "null"}}}},
    {"if": {"properties": {"status": {"const": "stop_required"}}},
     "then": {"properties": {"candidates": {"minItems": 1}}}},
    {"if": {"properties": {"completeness": {"const": "partial"}}},
     "then": {"properties": {"candidates": {"minItems": 1}}}},
]


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"allOf": PLAN_RULES})
    plan_id: Annotated[str, WithJsonSchema(UUID_SCHEMA)]
    created_at: DateTimeOut
    status: Literal["reachable_without_stop", "stop_required", "no_suitable_stations"]
    reason: Reason | None
    completeness: Literal["complete", "partial"]
    unchecked_station_ids: list[StationId]
    timezone: Annotated[str, Field(min_length=1)]
    route: RouteOut
    fuel: FuelOut
    display: PlanDisplay
    candidates: list[Candidate]
    excluded: list[Excluded]
    constraints: Constraints = None
    destination: PointOut = None

    @model_validator(mode="after")
    def status_rules(self):
        # The contract's if/then rules, enforced on every answer (a bug here, never a guess
        # for the client): no_suitable ⇔ reason, complete, no candidates; partial ⇒ ≥ 1.
        if self.status == "no_suitable_stations":
            if self.reason is None or self.completeness != "complete" or self.candidates:
                raise ValueError("no_suitable_stations breaks the contract rules")
        elif self.reason is not None:
            raise ValueError("reason only with no_suitable_stations")
        if (self.status == "stop_required" or self.completeness == "partial") and not self.candidates:
            raise ValueError("stop_required/partial need a candidate")
        return self


INTERNAL_EXTRA = {
    "required": ["constraints", "destination"],
    "properties": {"route": {"required": ["distance_m", "duration_s", "geometry"]},
                   "constraints": {"type": "object"}, "destination": {"type": "object"},
                   "candidates": {"items": {"required": ["offset_along_route_m"]}},
                   "excluded": {"items": {"required": ["offset_along_route_m"]}}}}


def _openapi_with_internal_plan():
    """getPlanInternal answers InternalPlan = allOf [Plan, required internal parts], as in the
    contract; the runtime model is Plan with those parts present."""
    schema = _generated_openapi()
    op = schema["paths"]["/internal/v1/plans/{plan_id}"]["get"]
    op["responses"]["200"]["content"]["application/json"]["schema"] = {
        "allOf": [{"$ref": "#/components/schemas/Plan"}, INTERNAL_EXTRA]}
    return schema


_generated_openapi = app.openapi
app.openapi = _openapi_with_internal_plan

# --- dependency answers → contract errors ----------------------------------------------------


def _fail(status: int, code: str, detail: str, reason: str) -> ProblemError:
    (log.warning if status == 504 else log.error)(code, extra={"code": code, "reason": reason})
    return ProblemError(status, code, detail)


ROUTING_DOWN = ("routing_error", "Сервис маршрутов недоступен или ответил ошибкой. Не удалось рассчитать маршрут.")
ROUTING_SLOW = ("routing_timeout", "Не удалось рассчитать маршрут. Повторите запрос позже.")


def _routing_failure(cause) -> ProblemError:
    """cause: DepTimeout, DepDown or the HTTP status of an unusable routing answer."""
    if isinstance(cause, DepTimeout) or cause == 504:
        return _fail(504, *ROUTING_SLOW, reason="timeout" if isinstance(cause, Exception) else "http_504")
    reason = f"http_{cause}" if isinstance(cause, int) else f"{type(cause).__name__}:{str(cause)[:60]}"
    return _fail(502, *ROUTING_DOWN, reason=reason)


def _is_num(v) -> bool:
    return isinstance(v, (int, Decimal)) and not isinstance(v, bool)


def _nums(obj: dict, names) -> bool:
    return isinstance(obj, dict) and all(_is_num(obj.get(n)) and obj[n] >= 0 for n in names)


async def _vehicle(body: PlanIn, owner: str, rid: str, *, on_behalf_always: bool = False) -> dict:
    req = {"reserve_l": body.reserve_l, "fuel": body.fuel.as_body(), "distances_m": []}
    if "vehicle_id" in body.model_fields_set:
        req["vehicle_id"] = body.vehicle_id
        on_behalf = owner
    else:
        req.update(fuel_type=body.vehicle.fuel_type, tank_l=body.vehicle.tank_l,
                   consumption_l_per_100km=body.vehicle.consumption_l_per_100km)
        # B6: during a recalculation every call to vehicle carries the trip owner (rest.md)
        on_behalf = owner if on_behalf_always else None
    try:
        status, data = await deps.range(req, on_behalf, rid)
    except DepTimeout:
        raise _fail(504, "vehicle_timeout", "Сервис профиля авто не ответил вовремя.", "timeout")
    except DepDown as exc:
        raise _fail(502, "vehicle_error", "Сервис профиля авто недоступен.", str(exc)[:60])
    if status == 404:
        raise ProblemError(404, "vehicle_not_found", "Профиль автомобиля не найден.")
    if status == 422:
        # The driver's input is wrong (fuel above the tank, …): vehicle's answer as it is.
        errors = data.get("errors") if isinstance(data, dict) else None
        detail = data.get("detail") if isinstance(data, dict) and isinstance(data.get("detail"), str) \
            else "Проверьте значения полей."
        raise ProblemError(422, "validation_failed", detail,
                           errors=errors if isinstance(errors, list) else None)
    v = data.get("vehicle") if isinstance(data, dict) else None
    if status != 200 or not _nums(v, ("tank_l", "consumption_l_per_100km")) \
            or v.get("fuel_type") not in FuelType.__args__ or v["consumption_l_per_100km"] <= 0:
        raise _fail(502, "vehicle_error", "Сервис профиля авто ответил ошибкой.", f"http_{status}")
    return v


async def _base_route(body: PlanIn, rid: str) -> dict:
    try:
        status, data = await deps.route(body.origin.model_dump(), body.destination.model_dump(), rid)
    except (DepTimeout, DepDown) as exc:
        raise _routing_failure(exc)
    if status == 404 and isinstance(data, dict) and data.get("code") == "no_route":
        log.info("no_route", extra={"code": "no_route"})
        raise ProblemError(422, "no_route", "Маршрут между точками не найден: нет дорожной связи "
                                            "или точка вне дорожного графа.")
    geom = data.get("geometry") if isinstance(data, dict) else None
    if status != 200 or not _nums(data, ("distance_m", "duration_s")) or not isinstance(geom, dict) \
            or not isinstance(geom.get("coordinates"), list) or len(geom["coordinates"]) < 2:
        raise _routing_failure(status)
    return data


async def _corridor(geometry: dict, buffer_m: Decimal, rid: str) -> list[dict]:
    try:
        status, data = await deps.corridor(geometry, buffer_m, CORRIDOR_LIMIT, rid)
    except DepTimeout:
        raise _fail(504, "catalog_timeout", "Каталог АЗС не ответил вовремя.", "timeout")
    except DepDown as exc:
        raise _fail(502, "catalog_error", "Каталог АЗС недоступен.", str(exc)[:60])
    stations = data.get("stations") if isinstance(data, dict) else None
    if status != 200 or not isinstance(stations, list):
        raise _fail(502, "catalog_error", "Каталог АЗС ответил ошибкой.", f"http_{status}")
    out = []
    for s in stations:
        try:
            out.append({"station_id": s["station_id"], "name": s["name"], "brand": s["brand"],
                        "location": {"lat": s["location"]["lat"], "lon": s["location"]["lon"]},
                        "fuel_types": list(s["fuel_types"]), "opening_hours": s["opening_hours"],
                        "timezone": s["timezone"],
                        "offset_along_route_m": exact(s["offset_along_route_m"]),
                        "distance_from_line_m": exact(s["distance_from_line_m"])})
        except (KeyError, TypeError, ValueError):
            raise _fail(502, "catalog_error", "Каталог АЗС ответил в неожиданном формате.", "body")
    if len(out) >= CORRIDOR_LIMIT:
        # catalog has no "truncated" flag for the corridor: the list may be cut at the limit
        log.warning("corridor_at_limit", extra={"count": len(out)})
    return out


OK_FIELDS = ("distance_to_station_m", "duration_to_station_s", "distance_via_station_m",
             "duration_via_station_s")


async def _detour_batch(body: PlanIn, batch: list[dict], rid: str):
    """→ (results by id, unchecked {id: timeout|error}, answered: bool)."""
    req = [{"station_id": s["station_id"], "location": s["location"]} for s in batch]
    try:
        status, data = await deps.detours(body.origin.model_dump(), body.destination.model_dump(), req, rid)
    except DepTimeout:
        return {}, {s["station_id"]: "timeout" for s in batch}, False
    except DepDown as exc:
        log.error("routing_error", extra={"code": "routing_error", "reason": str(exc)[:60]})
        return {}, {s["station_id"]: "error" for s in batch}, False
    base = data.get("base") if isinstance(data, dict) else None
    results = data.get("results") if isinstance(data, dict) else None
    if status != 200 or not _nums(base, ("distance_m", "duration_s")) or not isinstance(results, list):
        cause = "timeout" if status == 504 else "error"
        log.warning("detour_batch_failed", extra={"code": "routing_" + cause, "status": status,
                                                   "count": len(batch)})
        return {}, {s["station_id"]: cause for s in batch}, False
    found, unchecked = {}, {}
    by_id = {r.get("station_id"): r for r in results if isinstance(r, dict)}
    for s in batch:
        r = by_id.get(s["station_id"])
        st = r.get("status") if r else None
        if st == "ok" and _nums(r, OK_FIELDS) and _is_num(r.get("detour_s")):
            found[s["station_id"]] = {"status": "ok", "base_duration_s": exact(base["duration_s"]),
                                      **{k: exact(r[k]) for k in OK_FIELDS + ("detour_s",)}}
        elif st == "no_route":
            found[s["station_id"]] = {"status": "no_route"}
        else:
            unchecked[s["station_id"]] = "timeout" if st == "timeout" else "error"
    return found, unchecked, True


async def _detours(body: PlanIn, stations: list[dict], fuel_type: str, rid: str,
                   behind: frozenset[str] = frozenset()):
    # stations behind the position (StopMissed.behind_station_ids) are excluded by id: no
    # road check is spent on them
    routable = [s for s in stations if fuel_type in s["fuel_types"] and s["station_id"] not in behind]
    cap = BATCH_SIZE * MAX_BATCHES
    # beyond one wave: an honest gap, caused by the planner's own limit, not by routing (D9)
    unchecked = {s["station_id"]: "capacity" for s in routable[cap:]}
    if unchecked:
        log.warning("detour_capacity_exceeded", extra={"count": len(unchecked)})
    routable = routable[:cap]
    batches = [routable[i:i + BATCH_SIZE] for i in range(0, len(routable), BATCH_SIZE)]
    answers = await asyncio.gather(*(_detour_batch(body, b, rid) for b in batches))
    found = {}
    for res, miss, _ in answers:
        found.update(res)
        unchecked.update(miss)
    if batches and not any(answered for _, _, answered in answers):
        # routing did not answer at all: a dependency failure, not "partly checked"
        timeout = any(v == "timeout" for v in unchecked.values())
        raise _fail(504, *ROUTING_SLOW, reason="all_batches") if timeout else \
            _fail(502, *ROUTING_DOWN, reason="all_batches")
    return found, unchecked


# --- operations -----------------------------------------------------------------------------

def _service_principal(request: Request, _doc=Depends(service_bearer_scheme)) -> Principal:
    verifier = request.app.state.verifier
    claims = verifier.verify(bearer(request), verifier.settings.internal_audience)
    return Principal(sub=claims["sub"], kind="service")


def _public(body: dict) -> dict:
    out = {k: v for k, v in body.items() if k not in ("constraints", "destination")}
    out["route"] = {k: v for k, v in body["route"].items() if k != "geometry"}
    return out


@app.post("/v1/plans", response_model=Plan, response_model_exclude_unset=True, tags=["planner"],
          summary="Рассчитать план заправки",
          responses=problem_responses(400, 401, 404, 422, 502, 503, 504))
async def create_plan(body: PlanIn, request: Request, who: Principal = Depends(user_principal)):
    rid = request_id_var.get()
    full = await compute(body, who.sub, rid)
    # db.run blocks up to DB_QUERY_TIMEOUT_S: run it off the event loop
    await run_in_threadpool(request.app.state.db.run, lambda conn: store_plan(conn, full, who.sub, rid))
    return _public(full)


def store_plan(conn, full: dict, owner: str, rid: str) -> None:
    conn.execute(
        "INSERT INTO plans (plan_id, owner_sub, status, request_id, created_at, body)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (full["plan_id"], owner, full["status"], rid if UUID_RE.fullmatch(rid or "") else None,
         full["created_at"], Jsonb(full)))


async def compute(body: PlanIn, owner: str, rid: str, *, behind: frozenset[str] = frozenset(),
                  recalculation: bool = False) -> dict:
    """The whole calculation of one plan (POST /v1/plans and the StopMissed recalculation):
    → the InternalPlan body with a new plan_id, not yet stored. Raises ProblemError with the
    contract codes. `behind` — station ids excluded with behind_position (StopMissed.v1)."""
    vehicle_task = asyncio.ensure_future(_vehicle(body, owner, rid, on_behalf_always=recalculation))
    route_task = asyncio.ensure_future(_base_route(body, rid))
    done = await asyncio.gather(vehicle_task, route_task, return_exceptions=True)
    for result in done:  # the driver's input (vehicle) first, then the route
        if isinstance(result, BaseException):
            raise result
    v, route = done
    by_profile = "vehicle_id" in body.model_fields_set
    if by_profile:
        # The profile as vehicle publishes it in this one answer (JSON numbers, doubles): the
        # whole plan uses this single version, even if the profile is edited meanwhile (Codex
        # review of f4f49a9, D6). A stored 7.0000000000000001 is published as 7.0 and planned
        # as 7.0, the value the driver sees in the profile (decision of the lead, B5).
        fuel_type, tank, cons = v["fuel_type"], exact(v["tank_l"]), exact(v["consumption_l_per_100km"])
    else:
        # The driver's own numbers, exactly as typed (Codex review of 312faa7, D1): not the
        # double that vehicle echoes back. vehicle has already checked them (fuel ≤ tank).
        fuel_type = body.vehicle.fuel_type
        tank, cons = exact(body.vehicle.tank_l), exact(body.vehicle.consumption_l_per_100km)
    sent = body.fuel.model_fields_set
    fuel_l = (tank if "full_tank" in sent else tank * exact(body.fuel.fuel_pct) / 100
              if "fuel_pct" in sent else exact(body.fuel.fuel_l))
    vehicle = planning.Vehicle(fuel_type, tank, cons, fuel_l, exact(body.reserve_l))

    buffer_m = body.corridor_buffer_m if body.corridor_buffer_m is not None else DEFAULT_BUFFER_M
    stations = await _corridor(route["geometry"], buffer_m, rid)
    detours, unchecked = await _detours(body, stations, vehicle.fuel_type, rid, behind)
    departure = datetime.fromisoformat(body.departure_at)
    try:
        result = planning.evaluate(planning.Inputs(
            vehicle=vehicle, route_distance_m=exact(route["distance_m"]),
            route_duration_s=exact(route["duration_s"]), departure=departure,
            max_detour_min=exact(body.max_detour_min), plan_timezone=PLAN_TZ,
            stations=stations, detours=detours, unchecked=unchecked,
            capacity=BATCH_SIZE * MAX_BATCHES, behind_ids=behind))
    except OverflowError:
        # an engine duration so large that the arrival is past the calendar: input-like error
        raise ProblemError(422, "validation_failed", "Время прибытия выходит за пределы календаря.",
                           errors=[{"field": "departure_at", "code": "datetime_range"}])
    except planning.NoCandidatesButUnchecked as exc:
        n = len(exc.unchecked)
        verb = "не проверена" if planning.stations_word(n).endswith("станция") else "не проверены"
        detail = (f"Подходящих АЗС не найдено, но {planning.stations_word(n)} {verb}: "
                  f"{exc.causes}. Это не «АЗС нет». {exc.advice}")
        if exc.timeout:  # a timeout among the causes keeps 504
            raise _fail(504, "partial_dependency_timeout", detail, reason=f"unchecked={len(exc.unchecked)}")
        raise _fail(502, "partial_dependency_failure", detail, reason=f"unchecked={len(exc.unchecked)}")

    plan_id = str(uuid.uuid4())
    created = datetime.now(ZoneInfo(PLAN_TZ)).isoformat(timespec="seconds")
    full = {"plan_id": plan_id, "created_at": created, **result,
            "constraints": {"fuel_type": vehicle.fuel_type, "tank_l": planning.num(tank),
                            "consumption_l_per_100km": planning.num(cons),
                            "reserve_l": planning.num(vehicle.reserve_l),
                            "max_detour_min": planning.num(exact(body.max_detour_min)),
                            "timezone": PLAN_TZ},
            "destination": {"lat": float(body.destination.lat), "lon": float(body.destination.lon)}}
    full["route"]["geometry"] = {"type": "LineString",
                                 "coordinates": [[float(c) for c in p] for p in route["geometry"]["coordinates"]]}
    for item in full["candidates"] + full["excluded"]:
        item["location"] = {"lat": float(item["location"]["lat"]), "lon": float(item["location"]["lon"])}
    Plan.model_validate(full)  # the contract rules hold before anything is stored
    log.info(f"plan_created plan_id={plan_id} status={result['status']} "
             f"candidates={len(result['candidates'])} excluded={len(result['excluded'])} "
             f"unchecked={len(result['unchecked_station_ids'])} completeness={result['completeness']}",
             extra={"code": result["status"], "count": len(stations)})
    return full


def _load(request: Request, plan_id: str, owner: str) -> dict:
    # Same format as in bodies; another spelling names no plan: 404, as for a foreign one.
    if not UUID_RE.fullmatch(plan_id):
        raise ProblemError(404, "plan_not_found", "План не найден.")
    row = request.app.state.db.run(lambda conn: conn.execute(
        "SELECT owner_sub, body FROM plans WHERE plan_id = %s", (plan_id,)).fetchone())
    if row is None:
        raise ProblemError(404, "plan_not_found", "План не найден.")
    if row[0] != owner:
        log.warning(f"owner_mismatch plan_id={plan_id}", extra={"code": "owner_mismatch"})
        raise ProblemError(404, "plan_not_found", "План не найден.")
    return row[1]


PlanIdPath = Annotated[str, WithJsonSchema(UUID_SCHEMA)]


@app.get("/v1/plans/{plan_id}", response_model=Plan, response_model_exclude_unset=True,
         tags=["planner"], summary="План владельца; чужой или несуществующий — 404",
         responses=problem_responses(401, 404, 503))
def get_plan(plan_id: PlanIdPath, request: Request, who: Principal = Depends(user_principal)):
    return _public(_load(request, plan_id, who.sub))


@app.get("/internal/v1/plans/{plan_id}", response_model=Plan, response_model_exclude_unset=True,
         tags=["internal"], summary="План с геометрией и ограничениями (для trip)",
         responses=problem_responses(400, 401, 403, 404, 503))
def get_plan_internal(plan_id: PlanIdPath, request: Request,
                      who: Principal = Depends(_service_principal)):
    obo = request.headers.get("x-on-behalf-of") or None
    if obo is None:
        raise ProblemError(400, "on_behalf_of_required", "Нужен заголовок X-On-Behalf-Of.")
    owner = resolve_owner("service", who.sub, obo, request.app.state.settings.on_behalf_allowed_callers)
    return _load(request, plan_id, owner)


# --- background: StopMissed consumer and PlanReady relay (B6, #7) ------------------------------
# Started with the process (lifespan), never at import: make contracts imports this module.
_template_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _lifespan(a):
    from frp_platform import bus  # noqa: PLC0415

    from . import replan  # noqa: PLC0415

    async with _template_lifespan(a):
        bg.loop = asyncio.get_running_loop()
        bg.relay = bus.OutboxRelay(a.state.db, RABBITMQ_URL, name="planner-relay")
        worker = replan.Worker(db=a.state.db, compute=compute, store_plan=store_plan, plan_in=PlanIn,
                               loop_ref=lambda: bg.loop, relay_ref=lambda: bg.relay, timezone=PLAN_TZ,
                               lease_s=LEASE_S, delays_ms=RETRY_DELAYS_MS, busy_ms=BUSY_RETRY_MS,
                               db_retry_ms=DB_RETRY_MS, fault=FAULT)
        bg.consumer = bus.Consumer(RABBITMQ_URL, replan.STOP_MISSED_QUEUE, replan.STOP_MISSED_KEY,
                                   worker.handle, prefetch=1, name="planner-consumer")
        if FAULT:
            log.warning(f"test fault point enabled: {FAULT}", extra={"code": "fault_enabled"})
        bg.relay.start()
        bg.consumer.start()
        yield
        bg.consumer.close()
        bg.relay.close()
        await deps.close()


app.router.lifespan_context = _lifespan

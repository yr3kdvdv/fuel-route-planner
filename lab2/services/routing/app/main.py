"""routing service (B4, #5): road routes and detours through a fuel station.

Contract: lab2/contracts/openapi/routing.v1.json. No database of its own: the road graph
lives in the engine (OSRM, or the fixed test graph). Units: metres and seconds, unrounded
(see app/units.py). Both operations are internal (planner, service token only).

* POST /internal/v1/routes  - one route origin -> destination.
* POST /internal/v1/detours - the base route and, for each station, the route
  origin -> station -> destination from the same position to the same finish. The first leg
  is "to the station", the total is "via the station", detour_s = via - base.
  The base route and every station run in parallel, each limited by OSRM_TIMEOUT_S, so the
  whole call stays inside the planner's 3 s budget. Whether a detour is acceptable
  (detour_s <= max_detour_min * 60) is decided by the planner (B5), not here.

Configuration (environment only):
  ROUTING_ENGINE=osrm|fixture   required
  OSRM_URL                      required for osrm, e.g. http://osrm:5000
  OSRM_PROFILE=driving          OSRM profile name in the URL
  OSRM_TIMEOUT_S=2.5            limit of one OSRM call, connect included
  ROUTING_FIXTURE_FILE          required for fixture: graph JSON
  ROUTING_MAX_SNAP_M=1000       a point farther from the nearest road is outside the graph
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Annotated, Literal

from fastapi import Depends, Request
from fastapi.security import HTTPBearer
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, WithJsonSchema
from pydantic import field_validator, model_validator
from pydantic_core import PydanticCustomError

from frp_platform.app import create_app
from frp_platform.auth import Principal, bearer
from frp_platform.config import ConfigError, Settings
from frp_platform.errors import ProblemError, problem_responses

from .engine import Engine, EngineError, EngineTimeout, FixtureEngine, NoRoute, OsrmEngine, Route
from .units import difference_s

log = logging.getLogger("routing")
settings = Settings.from_env(needs_database=False)


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, "").strip() or default
    if not value:
        raise ConfigError(f"missing required environment variable {name}")
    return value


def _positive(name: str, default: str) -> float:
    raw = _env(name, default)
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"environment variable {name} must be a number") from None
    if not value > 0:
        raise ConfigError(f"environment variable {name} must be > 0")
    return value


def build_engine() -> Engine:
    kind = _env("ROUTING_ENGINE")
    max_snap_m = _positive("ROUTING_MAX_SNAP_M", "1000")
    if kind == "osrm":
        return OsrmEngine(_env("OSRM_URL"), profile=_env("OSRM_PROFILE", "driving"),
                          timeout_s=_positive("OSRM_TIMEOUT_S", "2.5"), max_snap_m=max_snap_m)
    if kind == "fixture":
        return FixtureEngine(_env("ROUTING_FIXTURE_FILE"), max_snap_m)
    raise ConfigError("environment variable ROUTING_ENGINE must be osrm or fixture")


engine = build_engine()
app = create_app(settings, title="routing · дороги и объезды",
                 extra_ready_checks={engine.name: engine.ping})
log.info("engine_selected", extra={"reason": engine.name})

service_bearer_scheme = HTTPBearer(scheme_name="serviceBearer", auto_error=False,
                                   description="Сервисный JWT (sub = svc:<имя>, aud = internal).")


def service_principal(request: Request, _doc=Depends(service_bearer_scheme)) -> Principal:
    """Only a service token (aud = internal audience). A user token gets 401 token_invalid."""
    verifier = request.app.state.verifier
    claims = verifier.verify(bearer(request), verifier.settings.internal_audience)
    return Principal(sub=claims["sub"], kind="service")


# --- request models (constraints as in the contract; make contracts K4 compares) -----------

def _number_only(value):
    # JSON number only: "47.1" and true are a type error (400), as in catalog and vehicle.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PydanticCustomError("float_type", "Input should be a JSON number")
    return float(value)


def coordinate(*, ge: float, le: float, description: str):
    return Annotated[float, BeforeValidator(_number_only), Field(ge=ge, le=le, allow_inf_nan=False),
                     WithJsonSchema({"type": "number", "minimum": ge, "maximum": le,
                                     "description": description})]


class Point(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: coordinate(ge=-90, le=90, description="Широта WGS 84, градусы.")
    lon: coordinate(ge=-180, le=180, description="Долгота WGS 84, градусы.")

    def pair(self) -> tuple[float, float]:
        return (self.lat, self.lon)


StationId = Annotated[str, Field(pattern=r"^st-[a-z0-9.-]+$",
                                 description="Идентификатор станции каталога.")]


class RouteQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origin: Point
    destination: Point


class StationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    station_id: StationId
    location: Point


class DetourQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origin: Point
    destination: Point
    stations: list[StationIn] = Field(min_length=1, max_length=25)

    @field_validator("stations")
    @classmethod
    def unique_ids(cls, stations: list[StationIn]) -> list[StationIn]:
        # Results are matched by station_id: the same id twice would be ambiguous.
        seen: set[str] = set()
        for s in stations:
            if s.station_id in seen:
                raise PydanticCustomError("duplicate_station_id", "station_id must be unique")
            seen.add(s.station_id)
        return stations


# --- response models ---------------------------------------------------------------------

Metres = Annotated[float, Field(ge=0, description="Метры.")]
Seconds = Annotated[float, Field(ge=0, description="Секунды.")]
Position = Annotated[list[float], Field(min_length=2, max_length=2)]


class LineString(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["LineString"]
    coordinates: list[Position] = Field(min_length=2, description="[[lon, lat], …]")


class RouteOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    distance_m: Metres
    duration_s: Seconds
    geometry: LineString


class BaseOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    distance_m: Metres
    duration_s: Seconds


OK_FIELDS = ("distance_to_station_m", "duration_to_station_s", "distance_via_station_m",
             "duration_via_station_s", "detour_s")


def _detour_result_schema(schema: dict) -> None:
    """Publish the contract's schema: numbers are plain `number` (never null; absent fields
    are left out of the answer, not sent as null) and status=ok requires all five."""
    for name in OK_FIELDS:
        prop = schema["properties"][name]
        prop.pop("default", None)
        prop.pop("anyOf", None)
        prop.pop("title", None)
        prop["type"] = "number"
        if name != "detour_s":
            prop["minimum"] = 0
    schema["if"] = {"properties": {"status": {"const": "ok"}}}
    schema["then"] = {"required": list(OK_FIELDS)}


class DetourResult(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra=_detour_result_schema)
    station_id: StationId
    status: Literal["ok", "no_route", "error", "timeout"]
    distance_to_station_m: float | None = Field(None, ge=0, description="Метры по дороге до станции.")
    duration_to_station_s: float | None = Field(None, ge=0, description="Секунды до станции.")
    distance_via_station_m: float | None = Field(None, ge=0, description="Метры всего пути через станцию.")
    duration_via_station_s: float | None = Field(None, ge=0, description="Секунды всего пути через станцию.")
    detour_s: float | None = Field(None, description="duration_via_station_s − base.duration_s, секунды.")

    @model_validator(mode="after")
    def ok_has_numbers(self):
        # The same if/then as the contract, enforced on every answer: status=ok without one
        # of the five numbers is a bug here, never something the planner has to guess about.
        if self.status == "ok" and any(getattr(self, f) is None for f in OK_FIELDS):
            raise ValueError("status ok requires all five numbers")
        return self


class DetourList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base: BaseOut
    results: list[DetourResult]


NO_ROUTE_404 = {404: {
    "description": "Маршрута нет (точка вне графа или нет связи). planner превращает это в 422 no_route.",
    "content": {"application/problem+json": {"schema": {"allOf": [
        {"$ref": "#/components/schemas/Problem"},
        {"properties": {"status": {"const": 404}, "code": {"const": "no_route"}}}]}}}}}


def _engine_problem(exc: Exception, no_route_status: int) -> ProblemError:
    """Map an engine failure of the base route to the contract. Details stay in the log."""
    if isinstance(exc, NoRoute):
        log.info("no_route", extra={"reason": exc.reason, "code": "no_route"})
        return ProblemError(no_route_status, "no_route",
                            "Маршрут между точками не найден: точка вне дорожного графа или нет связи.")
    if isinstance(exc, EngineTimeout):
        log.warning("osrm_timeout", extra={"code": "osrm_timeout"})
        return ProblemError(504, "osrm_timeout", "Дорожный движок не ответил вовремя.")
    log.error("osrm_error", extra={"code": "osrm_error", "reason": str(exc)[:80]})
    return ProblemError(502, "osrm_error", "Дорожный движок недоступен или ответил ошибкой.")


async def _route(points) -> Route | Exception:
    try:
        return await engine.route(points)
    except (NoRoute, EngineError, EngineTimeout) as exc:
        return exc


@app.post("/internal/v1/routes", response_model=RouteOut, tags=["internal"],
          summary="Базовый маршрут", description="Внутренний (planner). OSRM таймаут 2.5 с.",
          responses={**problem_responses(400, 401), **NO_ROUTE_404,
                     **problem_responses(422, 502, 504)})
async def route(body: RouteQuery, who: Principal = Depends(service_principal)):
    result = await _route([body.origin.pair(), body.destination.pair()])
    if isinstance(result, Exception):
        raise _engine_problem(result, 404)
    return {"distance_m": result.distance_m, "duration_s": result.duration_s,
            "geometry": {"type": "LineString", "coordinates": result.geometry}}


def _station_result(station_id: str, base: Route, via: Route | Exception) -> dict:
    if isinstance(via, NoRoute):
        return {"station_id": station_id, "status": "no_route"}
    if isinstance(via, EngineTimeout):
        return {"station_id": station_id, "status": "timeout"}
    if isinstance(via, Exception):
        return {"station_id": station_id, "status": "error"}
    if len(via.legs) != 2:  # adapters guarantee it; a broken engine answer is an error
        log.error("osrm_error", extra={"code": "osrm_error", "reason": "legs"})
        return {"station_id": station_id, "status": "error"}
    to_station = via.legs[0]  # leg origin -> station; legs[1] is station -> destination
    return {"station_id": station_id, "status": "ok",
            "distance_to_station_m": to_station.distance_m,
            "duration_to_station_s": to_station.duration_s,
            "distance_via_station_m": via.distance_m,
            "duration_via_station_s": via.duration_s,
            "detour_s": difference_s(via.duration_s, base.duration_s)}


@app.post("/internal/v1/detours", response_model=DetourList, response_model_exclude_none=True,
          tags=["internal"], summary="Объезды до станций",
          description="Внутренний (planner). До 25 станций, OSRM-вызовы параллельно, весь вызов < 3 с.",
          responses=problem_responses(400, 401, 422, 502, 504))
async def detours(body: DetourQuery, who: Principal = Depends(service_principal)):
    origin, destination = body.origin.pair(), body.destination.pair()
    base_task = asyncio.ensure_future(_route([origin, destination]))
    via_tasks = [asyncio.ensure_future(_route([origin, s.location.pair(), destination]))
                 for s in body.stations]
    base = await base_task
    if isinstance(base, Exception):
        for t in via_tasks:
            t.cancel()
        # The base route is the reference for every detour: without it there is no answer.
        raise _engine_problem(base, 422)
    vias = await asyncio.gather(*via_tasks)
    results = [_station_result(s.station_id, base, v) for s, v in zip(body.stations, vias)]
    statuses = [r["status"] for r in results]
    for status in ("no_route", "error", "timeout"):
        if status in statuses:
            log.warning("detour_station_" + status, extra={"count": statuses.count(status)})
    log.info("detours_done", extra={"count": len(results), "reason": engine.name})
    return {"base": {"distance_m": base.distance_m, "duration_s": base.duration_s},
            "results": results}

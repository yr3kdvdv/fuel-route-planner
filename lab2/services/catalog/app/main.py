"""catalog service (B2, #3): station storage in PostGIS and geo search.

The catalog only finds *candidates*: every distance here is a straight line on the WGS 84
spheroid. Whether a station is reachable by road, and how long the detour is, is decided
by routing and planner, never here.

Coordinates: objects use {"lat", "lon"} in WGS 84 degrees. GeoJSON and bbox put the
longitude first: [lon, lat] and bbox=min_lon,min_lat,max_lon,max_lat. Distances: metres.

Contract: lab2/contracts/openapi/catalog.v1.json.
"""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from decimal import Decimal
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import Depends, Path, Query, Request
from fastapi.security import HTTPBearer
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictInt, WithJsonSchema
from pydantic import field_validator, model_validator
from pydantic_core import PydanticCustomError

from frp_platform.app import create_app
from frp_platform.auth import Principal, bearer, user_principal
from frp_platform.config import ConfigError, Settings
from frp_platform.errors import ProblemError, problem_responses
from frp_platform.types import json_number

log = logging.getLogger("catalog")
settings = Settings.from_env(needs_database=True)


def _callers(name: str) -> frozenset[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        raise ConfigError(f"missing required environment variable {name}")
    return frozenset(c.strip() for c in raw.split(",") if c.strip())


# Who may write stations (POST /internal/v1/stations/batch). Contract: only import.
BATCH_CALLERS = _callers("CATALOG_BATCH_CALLERS")

app = create_app(settings, title="catalog · каталог АЗС и геопоиск",
                 not_found_code="station_not_found")

FuelType = Literal["petrol", "diesel", "lpg", "cng", "electric"]
OsmType = Literal["node", "way", "relation"]
STATION_ID_RE = re.compile(r"^st-[a-z0-9.-]+$")
# Same pattern as the contract: four decimal numbers, no exponent, no NaN or Infinity.
BBOX_RE = re.compile(r"^-?\d+(\.\d+)?(,-?\d+(\.\d+)?){3}$")
BBOX_MAX_DEG = Decimal(2)
LIST_DEFAULT_LIMIT = 100
CORRIDOR_DEFAULT_LIMIT = 50
BATCH_MAX_ITEMS = 1000
LIST_PARAMS = {"bbox", "lat", "lon", "radius_m", "fuel_type", "brand", "limit"}
NOT_FOUND = ProblemError(404, "station_not_found", "Станция не найдена.")

service_bearer_scheme = HTTPBearer(scheme_name="serviceBearer", auto_error=False,
                                   description="Сервисный JWT (sub = svc:<имя>, aud = internal).")


def service_principal(request: Request, _doc=Depends(service_bearer_scheme)) -> Principal:
    """Internal operations accept only a service token (aud = internal audience).

    A user token has the wrong audience and gets 401 token_invalid, the same answer as a
    forged token. X-On-Behalf-Of is not used by the catalog: stations have no owner.
    """
    verifier = request.app.state.verifier
    claims = verifier.verify(bearer(request), verifier.settings.internal_audience)
    return Principal(sub=claims["sub"], kind="service")


def batch_writer(who: Principal = Depends(service_principal)) -> Principal:
    if who.sub not in BATCH_CALLERS:
        log.warning("batch_forbidden", extra={"caller": who.sub, "code": "forbidden_role"})
        raise ProblemError(403, "forbidden_role", "Этому сервису запись в каталог не разрешена.")
    return who


# --- field types -------------------------------------------------------------------------

def _number_only(value):
    # JSON number only: "47.1" and true are a type error (400), as in frp_platform.types.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PydanticCustomError("float_type", "Input should be a JSON number")
    return float(value)


def number(*, ge: float, le: float, description: str):
    return Annotated[float, BeforeValidator(_number_only), Field(ge=ge, le=le, allow_inf_nan=False),
                     WithJsonSchema({"type": "number", "minimum": ge, "maximum": le,
                                     "description": description})]


class Point(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: number(ge=-90, le=90, description="Широта WGS 84, градусы.")
    lon: number(ge=-180, le=180, description="Долгота WGS 84, градусы.")


# PostgreSQL bigint. The schema is written out as in the contract; FastAPI still rounds the
# integer bound to float in /openapi.json, see _openapi_with_exact_osm_id below.
OSM_ID_MAX = 2**63 - 1
OsmId = Annotated[StrictInt, Field(ge=1, le=OSM_ID_MAX),
                  WithJsonSchema({"type": "integer", "description": "ID объекта OSM.",
                                  "minimum": 1, "maximum": OSM_ID_MAX})]
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _contract_uuid(value):
    # Contract Uuid: lowercase, with hyphens. Anything else is a syntax error (400), as before.
    if not isinstance(value, str) or not UUID_RE.match(value):
        raise PydanticCustomError("uuid_parsing", "Input should be a lowercase UUID")
    return uuid.UUID(value)


ImportId = Annotated[uuid.UUID, BeforeValidator(_contract_uuid),
                     WithJsonSchema({"type": "string", "format": "uuid", "pattern": UUID_RE.pattern})]


# Response models carry the contract's constraints, so /openapi.json publishes them and
# FastAPI checks every answer against them (make contracts K4 compares with the contract).
def _no_default(schema: dict) -> None:
    schema.pop("default", None)


class Station(BaseModel):
    model_config = ConfigDict(extra="forbid")
    station_id: Annotated[str, Field(pattern=STATION_ID_RE.pattern,
                                     description="Идентификатор станции каталога.")]
    osm_type: OsmType
    osm_id: OsmId
    name: str = Field(description="Название.")
    brand: str | None = Field(description="Сеть.")
    location: Point
    fuel_types: Annotated[list[FuelType], Field(min_length=1)]
    opening_hours: str | None = Field(description="Строка OSM opening_hours или null (график неизвестен).")
    timezone: Annotated[str, Field(min_length=1, description="IANA-зона станции.")]


class ListStation(Station):
    # Present only in the radius mode: unset in bbox mode and dropped by
    # response_model_exclude_unset, so the published type stays "number", not nullable.
    distance_m: Annotated[float, Field(ge=0, json_schema_extra=_no_default,
                                       description="Метры по прямой от точки запроса (не по дорогам).")] = None


class StationList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stations: list[ListStation]
    truncated: bool


class CorridorStation(Station):
    offset_along_route_m: Annotated[float, Field(ge=0, description="Метры вдоль маршрута до проекции станции.")]
    distance_from_line_m: Annotated[float, Field(ge=0, description="Метры по прямой до линии маршрута. Не достижимость.")]


class CorridorList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stations: list[CorridorStation]


Coordinate = Annotated[list[Annotated[float, BeforeValidator(_number_only),
                                      Field(allow_inf_nan=False)]],
                       Field(min_length=2, max_length=2)]


class LineString(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["LineString"]
    coordinates: Annotated[list[Coordinate], Field(min_length=2, description="[[lon, lat], …]")]

    @field_validator("coordinates")
    @classmethod
    def lon_lat_ranges(cls, coords: list[list[float]]) -> list[list[float]]:
        for lon, lat in coords:
            if not (-180 <= lon <= 180 and -90 <= lat <= 90):
                raise PydanticCustomError("out_of_range",
                                          "Each position is [lon, lat] in WGS 84 degrees")
        if all(c == coords[0] for c in coords):
            raise PydanticCustomError("degenerate_line", "The line has zero length")
        return coords


class CorridorQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    geometry: LineString
    buffer_m: json_number(ge=1, le=10000, description="Метры.")
    fuel_type: FuelType | None = None
    limit: Annotated[StrictInt, Field(ge=1, le=200)] = CORRIDOR_DEFAULT_LIMIT


class StationUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid")
    osm_type: OsmType
    osm_id: OsmId
    name: str
    brand: str | None
    location: Point
    fuel_types: Annotated[list[FuelType], Field(min_length=1)]
    opening_hours: str | None
    timezone: Annotated[str, Field(min_length=1, description="IANA-зона станции.")]

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise PydanticCustomError("unknown_timezone", "Unknown IANA time zone")
        return value


class StationKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    osm_type: OsmType
    osm_id: OsmId


class Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    import_id: ImportId
    upserts: Annotated[list[StationUpsert], Field(max_length=BATCH_MAX_ITEMS)]
    deletes: Annotated[list[StationKey], Field(max_length=BATCH_MAX_ITEMS)]

    @model_validator(mode="after")
    def one_change_per_key(self) -> "Batch":
        seen = set()
        for item in [*self.upserts, *self.deletes]:
            key = (item.osm_type, item.osm_id)
            if key in seen:
                raise PydanticCustomError("duplicate_key",
                                          "One (osm_type, osm_id) may appear once per batch")
            seen.add(key)
        return self


class BatchResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    created: Annotated[int, Field(ge=0)]
    updated: Annotated[int, Field(ge=0)]
    unchanged: Annotated[int, Field(ge=0)]
    deleted: Annotated[int, Field(ge=0)]


# FastAPI's OpenAPI models store "maximum" as float, which rounds 2**63-1 up to 2**63 even
# though pydantic emits the exact integer. Put the exact bound back (only integers above
# 2**53 are affected, i.e. osm_id). make contracts (K4) compares it with the contract.
_generated_openapi = app.openapi


def _openapi_with_exact_osm_id() -> dict:
    schema = _generated_openapi()

    def fix(node):
        if isinstance(node, dict):
            if node.get("type") == "integer" and node.get("maximum") == float(OSM_ID_MAX):
                node["maximum"] = OSM_ID_MAX
            for value in node.values():
                fix(value)
        elif isinstance(node, list):
            for value in node:
                fix(value)

    fix(schema)
    return schema


app.openapi = _openapi_with_exact_osm_id


# --- SQL ---------------------------------------------------------------------------------

COLUMNS = ("s.station_id, s.osm_type, s.osm_id, s.name, s.brand, s.lat, s.lon, s.fuel_types,"
           " s.opening_hours, s.timezone")


def _station(row) -> dict:
    sid, otype, oid, name, brand, lat, lon, fuels, hours, tz = row[:10]
    return {"station_id": sid, "osm_type": otype, "osm_id": oid, "name": name, "brand": brand,
            "location": {"lat": lat, "lon": lon}, "fuel_types": list(fuels),
            "opening_hours": hours, "timezone": tz}


def _filters(fuel_type: str | None, brand: str | None, params: dict) -> str:
    sql = ""
    if fuel_type:
        sql += " AND s.fuel_types @> ARRAY[%(fuel)s]::text[]"
        params["fuel"] = fuel_type
    if brand is not None:
        sql += " AND lower(s.brand) = lower(%(brand)s)"
        params["brand"] = brand
    return sql


def _problem_422(field: str, code: str, detail: str) -> ProblemError:
    return ProblemError(422, "validation_failed", detail, errors=[{"field": field, "code": code}])


def _parse_bbox(raw: str) -> tuple[float, float, float, float]:
    if not BBOX_RE.match(raw):
        raise ProblemError(400, "bad_request",
                           "bbox — четыре числа через запятую: min_lon,min_lat,max_lon,max_lat.",
                           errors=[{"field": "bbox", "code": "pattern"}])
    # Decimal, not float: in binary floating point 32.2 - 30.2 = 2.0000000000000036, which
    # rejected a bbox of exactly 2°. The text matches BBOX_RE, so Decimal() cannot fail.
    min_lon, min_lat, max_lon, max_lat = (Decimal(v) for v in raw.split(","))
    if not (-180 <= min_lon <= 180 and -180 <= max_lon <= 180
            and -90 <= min_lat <= 90 and -90 <= max_lat <= 90):
        raise _problem_422("bbox", "out_of_range", "Координаты bbox вне диапазона WGS 84.")
    if min_lon >= max_lon or min_lat >= max_lat:
        raise _problem_422("bbox", "inverted",
                           "bbox перевёрнут: нужен порядок min_lon,min_lat,max_lon,max_lat.")
    if max_lon - min_lon > BBOX_MAX_DEG or max_lat - min_lat > BBOX_MAX_DEG:
        raise _problem_422("bbox", "too_large", "bbox больше 2°×2°. Приблизьте карту.")
    return float(min_lon), float(min_lat), float(max_lon), float(max_lat)


def reject_unknown_params(request: Request) -> None:
    unknown = sorted(set(request.query_params) - LIST_PARAMS)
    if unknown:
        raise ProblemError(400, "unknown_field", "В запросе есть неизвестный параметр.",
                           errors=[{"field": name, "code": "extra_forbidden"} for name in unknown])


# --- routes ------------------------------------------------------------------------------

@app.get("/v1/stations", response_model=StationList, response_model_exclude_unset=True,
         tags=["catalog"], summary="Станции в bbox или радиусе",
         description="Ровно один режим: `bbox=min_lon,min_lat,max_lon,max_lat` (≤ 2°×2°, края "
                     "включены, порядок по station_id) или `lat`+`lon`+`radius_m` (метры по "
                     "прямой, граница включена, порядок по distance_m). Фильтры `fuel_type` и "
                     "`brand` (без учёта регистра). Это кандидаты, а не дорожная достижимость.",
         responses=problem_responses(400, 401, 422, 503),
         dependencies=[Depends(reject_unknown_params)])
def list_stations(
    request: Request,
    who: Principal = Depends(user_principal),
    bbox: Annotated[str | None, Query(description="min_lon,min_lat,max_lon,max_lat, не больше 2°×2°.",
                                      json_schema_extra={"pattern": BBOX_RE.pattern})] = None,
    lat: Annotated[float | None, Query(ge=-90, le=90, allow_inf_nan=False)] = None,
    lon: Annotated[float | None, Query(ge=-180, le=180, allow_inf_nan=False)] = None,
    radius_m: Annotated[float | None, Query(ge=1, le=50000, allow_inf_nan=False,
                                            description="Метры.")] = None,
    fuel_type: Annotated[FuelType | None, Query()] = None,
    brand: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = LIST_DEFAULT_LIMIT,
):
    radius_given = [n for n, v in (("lat", lat), ("lon", lon), ("radius_m", radius_m)) if v is not None]
    if bbox is not None and radius_given:
        raise _problem_422("bbox", "mode_conflict", "Укажите либо bbox, либо lat+lon+radius_m.")
    params: dict = {"limit": limit + 1}  # one extra row tells whether the list is truncated
    if bbox is not None:
        params["min_lon"], params["min_lat"], params["max_lon"], params["max_lat"] = _parse_bbox(bbox)
        sql = (f"SELECT {COLUMNS} FROM stations s WHERE ST_Intersects(s.geom, ST_MakeEnvelope("
               "%(min_lon)s, %(min_lat)s, %(max_lon)s, %(max_lat)s, 4326))"
               + _filters(fuel_type, brand, params) + " ORDER BY s.station_id LIMIT %(limit)s")
    else:
        missing = [n for n in ("lat", "lon", "radius_m") if n not in radius_given]
        if missing:
            raise ProblemError(422, "validation_failed",
                               "Нужен bbox или все три параметра: lat, lon, radius_m.",
                               errors=[{"field": n, "code": "missing"} for n in missing])
        params.update(lat=lat, lon=lon, radius=radius_m)
        sql = (f"SELECT {COLUMNS}, ST_Distance(s.geom::geography, p.g) AS distance_m"
               " FROM stations s, (SELECT ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326)"
               "::geography AS g) p"
               # ST_DWithin uses the index with 1 m of slack; the exact, inclusive test is on
               # the same ST_Distance value the client receives (distance_m <= radius_m).
               " WHERE ST_DWithin(s.geom::geography, p.g, %(radius)s + 1)"
               " AND ST_Distance(s.geom::geography, p.g) <= %(radius)s"
               + _filters(fuel_type, brand, params)
               + " ORDER BY distance_m, s.station_id LIMIT %(limit)s")
    rows = request.app.state.db.run(lambda conn: conn.execute(sql, params).fetchall())
    stations = []
    for row in rows[:limit]:
        item = _station(row)
        if bbox is None:
            item["distance_m"] = row[10]
        stations.append(item)
    return {"stations": stations, "truncated": len(rows) > limit}


@app.get("/v1/stations/{station_id}", response_model=Station, tags=["catalog"],
         summary="Станция", responses=problem_responses(401, 404, 503))
def get_station(request: Request,
                station_id: Annotated[str, Path(
                    description="Станция.",
                    # Documented only: a malformed id is checked below and answers 404, the one
                    # error the contract lists for this operation (no 400 or 422 here).
                    json_schema_extra={"pattern": STATION_ID_RE.pattern})],
                who: Principal = Depends(user_principal)):
    if not STATION_ID_RE.match(station_id):
        raise NOT_FOUND
    row = request.app.state.db.run(lambda conn: conn.execute(
        f"SELECT {COLUMNS} FROM stations s WHERE s.station_id = %s", (station_id,)).fetchone())
    if row is None:
        raise NOT_FOUND
    return _station(row)


@app.post("/internal/v1/stations/corridor", response_model=CorridorList, tags=["catalog"],
          summary="Станции в коридоре маршрута",
          description="Внутренний (planner). Кандидаты на расстоянии ≤ buffer_m по прямой от "
                      "линии, по возрастанию offset_along_route_m. Без фильтра топлива, чтобы "
                      "planner объяснил fuel_type_mismatch. Дорожную достижимость не проверяет.",
          responses=problem_responses(400, 401, 422, 503))
def corridor(body: CorridorQuery, request: Request, who: Principal = Depends(service_principal)):
    params = {"line": json.dumps({"type": "LineString", "coordinates": body.geometry.coordinates}),
              "buffer": float(body.buffer_m), "limit": body.limit}
    sql = (f"SELECT {COLUMNS},"
           # Projection on the spheroid (PostGIS >= 3.4 geography functions). The planar
           # ST_LineLocatePoint(geometry) finds the nearest point in degrees, and a degree of
           # longitude at 47° N is 1.47 times shorter than a degree of latitude, so on a
           # diagonal route it picked the wrong point (651.80 m instead of 354.84 m).
           " ST_Length(ST_LineSubstring(l.g::geography, 0,"
           "     ST_LineLocatePoint(l.g::geography, s.geom::geography)))"
           " AS offset_along_route_m,"
           " ST_Distance(s.geom::geography, l.g::geography) AS distance_from_line_m"
           " FROM stations s, (SELECT ST_SetSRID(ST_GeomFromGeoJSON(%(line)s), 4326) AS g) l"
           " WHERE ST_DWithin(s.geom::geography, l.g::geography, %(buffer)s + 1)"
           " AND ST_Distance(s.geom::geography, l.g::geography) <= %(buffer)s"
           + _filters(body.fuel_type, None, params)
           + " ORDER BY offset_along_route_m, s.station_id LIMIT %(limit)s")
    rows = request.app.state.db.run(lambda conn: conn.execute(sql, params).fetchall())
    return {"stations": [{**_station(r), "offset_along_route_m": r[10],
                          "distance_from_line_m": r[11]} for r in rows]}


UPSERT_SQL = """
INSERT INTO stations (station_id, osm_type, osm_id, name, brand, lat, lon, fuel_types,
                      opening_hours, timezone, last_import_id)
VALUES (%(station_id)s, %(osm_type)s, %(osm_id)s, %(name)s, %(brand)s, %(lat)s, %(lon)s,
        %(fuel_types)s, %(opening_hours)s, %(timezone)s, %(import_id)s)
ON CONFLICT (osm_type, osm_id) DO UPDATE SET
    name = EXCLUDED.name, brand = EXCLUDED.brand, lat = EXCLUDED.lat, lon = EXCLUDED.lon,
    fuel_types = EXCLUDED.fuel_types, opening_hours = EXCLUDED.opening_hours,
    timezone = EXCLUDED.timezone, last_import_id = EXCLUDED.last_import_id, updated_at = now()
WHERE (stations.name, stations.brand, stations.lat, stations.lon, stations.fuel_types,
       stations.opening_hours, stations.timezone)
      IS DISTINCT FROM
      (EXCLUDED.name, EXCLUDED.brand, EXCLUDED.lat, EXCLUDED.lon, EXCLUDED.fuel_types,
       EXCLUDED.opening_hours, EXCLUDED.timezone)
RETURNING (xmax = 0) AS inserted
"""


@app.post("/internal/v1/stations/batch", response_model=BatchResult, tags=["catalog"],
          summary="Пачка изменений от import",
          description="Внутренний (import). Идемпотентно по ключу источника (osm_type, osm_id): "
                      "node/42 и way/42 — разные станции. Вся пачка — одна транзакция. Повтор "
                      "той же пачки даёт created=0, updated=0, deleted=0.",
          responses=problem_responses(400, 401, 403, 422, 503))
def batch_upsert(body: Batch, request: Request, who: Principal = Depends(batch_writer)):
    rows = [{"station_id": f"st-{u.osm_type}-{u.osm_id}", "osm_type": u.osm_type,
             "osm_id": u.osm_id, "name": u.name, "brand": u.brand, "lat": u.location.lat,
             "lon": u.location.lon, "fuel_types": sorted(set(u.fuel_types)),
             "opening_hours": u.opening_hours, "timezone": u.timezone,
             "import_id": body.import_id} for u in body.upserts]

    def apply(conn) -> dict:
        counts = {"created": 0, "updated": 0, "unchanged": 0, "deleted": 0}
        for row in rows:
            result = conn.execute(UPSERT_SQL, row).fetchone()
            if result is None:
                counts["unchanged"] += 1
            else:
                counts["created" if result[0] else "updated"] += 1
        for key in body.deletes:
            counts["deleted"] += conn.execute(
                "DELETE FROM stations WHERE osm_type = %s AND osm_id = %s",
                (key.osm_type, key.osm_id)).rowcount
        return counts

    counts = request.app.state.db.run(apply)
    log.info(f"batch_applied import_id={body.import_id} created={counts['created']}"
             f" updated={counts['updated']} unchanged={counts['unchanged']}"
             f" deleted={counts['deleted']}",
             extra={"caller": who.sub, "count": len(rows) + len(body.deletes)})
    return counts

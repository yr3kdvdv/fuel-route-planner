"""vehicle service (B3, #4): catalogue of modifications, owner profiles and range.

Contract: lab2/contracts/openapi/vehicle.v1.json, rules in lab2/contracts/rest.md (vehicle).

Units: litres, litres per 100 km, metres. Range arithmetic is exact: every input (a JSON
number or a numeric column) becomes a Fraction, so ``reachable`` is decided before any
rounding (19 L, reserve 5 L, 7 L/100 km → exactly 200 000 m; 200 001 m is not reachable).
Floats appear only when the answer is serialised, and ``display.range`` is the only
rounded value, for showing to the driver.

    range_m           = max(0, fuel_l − reserve_l) × 100 000 / consumption_l_per_100km
    fuel_at_arrival_l = fuel_l − distance_m × consumption_l_per_100km / 100 000
    reachable         = fuel_at_arrival_l ≥ reserve_l

JSON numbers in request bodies are parsed as Decimal, not float, so 200000.00000000001 m
stays above 200 000 m (a float would round it to 200000.0 and call it reachable). The
supported range is decided by the value, never by its spelling (1e30, 1.0e30 and
1000000000000000000000000000000 get the same answer): zero, or 1e-30 ≤ |x| < 1e31 with at
most 34 significant digits. Anything else is refused with 400 before any arithmetic: it
cannot be a real tank, distance or consumption, and it would make exact arithmetic expensive.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from decimal import Decimal
from fractions import Fraction
from typing import Annotated, Literal

from fastapi import Depends, Query, Request
from fastapi.routing import APIRoute
from fastapi.security import HTTPBearer
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, WithJsonSchema, model_validator
from pydantic_core import PydanticCustomError

from frp_platform.app import create_app
from frp_platform.auth import Principal, user_bearer_scheme, user_or_service_principal, user_principal
from frp_platform.config import Settings
from frp_platform.errors import ProblemError, problem_responses
from frp_platform.types import json_number

log = logging.getLogger("vehicle")
settings = Settings.from_env(needs_database=True)
app = create_app(settings, title="vehicle · профиль авто и запас хода",
                 not_found_code="vehicle_not_found")

MAX_EXPONENT, MAX_DIGITS = 30, 34


def _bad_number(text: str) -> json.JSONDecodeError:
    # JSONDecodeError → FastAPI reports json_invalid → 400 bad_request (template rules).
    return json.JSONDecodeError("number out of the supported range", text, 0)


def _supported(text: str) -> Decimal:
    """One rule for every JSON number literal (integer, fraction or exponent form)."""
    value = Decimal(text)  # exact; json only hands over valid number literals
    if value != 0:
        # Significant digits without trailing zeros (1.000e30 → 1). Not normalize(): it
        # rounds to the context precision (28 digits) and would hide a 35-digit literal.
        digits = len("".join(map(str, value.as_tuple().digits)).strip("0"))
        if abs(value.adjusted()) > MAX_EXPONENT or digits > MAX_DIGITS:
            raise _bad_number(text)
    return value


def _json_decimal(text: str) -> Decimal:
    return _supported(text)


def _json_int(text: str) -> int:
    _supported(text)  # checked before int(): no huge int is ever built
    return int(text)


class _ExactJsonRequest(Request):
    async def json(self):
        if not hasattr(self, "_json"):
            self._json = json.loads(await self.body(), parse_float=_json_decimal,
                                    parse_int=_json_int)
        return self._json


class ExactJsonRoute(APIRoute):
    """Business routes read JSON bodies with Decimal numbers (see the module docstring)."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def exact_handler(request: Request):
            return await handler(_ExactJsonRequest(request.scope, request.receive))

        return exact_handler


app.router.route_class = ExactJsonRoute  # routes below; /health and /ready have no body

service_bearer_scheme = HTTPBearer(scheme_name="serviceBearer", auto_error=False,
                                   description="Сервисный JWT (sub = svc:<имя>, aud = internal).")

FuelType = Literal["petrol", "diesel", "lpg", "cng", "electric"]
Source = Literal["catalog", "manual", "catalog_edited"]
# Copies of common.v1.json schemas, so the published OpenAPI equals the contract (K4).
UUID_SCHEMA = {"type": "string", "format": "uuid",
               "pattern": "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"}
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


def _uuid_text(value):
    # Contract Uuid is a lower-case hyphenated string. Pydantic alone would also take
    # "ABC…", 32 hex digits without hyphens or "{…}": all of them are format errors (400).
    if not isinstance(value, str):
        raise PydanticCustomError("uuid_type", "Input should be a UUID string")
    if not UUID_RE.fullmatch(value):
        raise PydanticCustomError("uuid_parsing", "Input should be a lower-case UUID")
    return value


def _json_true(value):
    # Literal[True] alone accepts 1 (1 == True). Only the JSON literal true is full_tank;
    # false stays a value error (422), any other type is a type error (400).
    if not isinstance(value, bool):
        raise PydanticCustomError("bool_type", "Input should be a JSON boolean")
    return value


Uuid = Annotated[uuid.UUID, WithJsonSchema(UUID_SCHEMA)]            # responses
UuidIn = Annotated[uuid.UUID, BeforeValidator(_uuid_text), WithJsonSchema(UUID_SCHEMA)]
Tank = json_number(gt=0, le=500, description="Литры, объём бака.")
Consumption = json_number(gt=0, le=100, description="Литры на 100 км.")
Label = Annotated[str, Field(max_length=80)]
CAR_FIELDS = ("fuel_type", "tank_l", "consumption_l_per_100km")
M_PER_100KM = 100_000

NOT_FOUND = ProblemError(404, "vehicle_not_found", "Профиль автомобиля не найден.")
MODEL_NOT_FOUND = ProblemError(404, "model_not_found", "Модификация не найдена в справочнике.")


def _invalid(detail: str, field: str, code: str) -> ProblemError:
    return ProblemError(422, "validation_failed", detail, errors=[{"field": field, "code": code}])


# Optional request fields below have a default of None but are not nullable: the default is
# never validated, while an explicit JSON null is a type error (400), as the contract has no
# null for them. Which fields the client sent is read from model_fields_set.

# --- catalogue -----------------------------------------------------------------------------

class ModelOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: Uuid
    make: str
    model: str
    year: int
    engine: str
    fuel_type: FuelType
    tank_l: Annotated[float, Field(gt=0, le=500, description="Литры, объём бака.")]
    consumption_l_per_100km: Annotated[float, Field(gt=0, le=100, description="Литры на 100 км.")]


class ModelList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    models: list[ModelOut]


MODEL_PARAMS = {"make", "model", "year"}
MODEL_COLUMNS = "model_id, make, model, year, engine, fuel_type, tank_l, consumption_l_per_100km"


def _model(row) -> ModelOut:
    mid, make, model, year, engine, fuel, tank, cons = row
    return ModelOut(model_id=mid, make=make, model=model, year=year, engine=engine,
                    fuel_type=fuel, tank_l=float(tank), consumption_l_per_100km=float(cons))


@app.get("/v1/vehicle-models", response_model=ModelList, tags=["vehicle"],
         summary="Справочник модификаций: марка, модель, год → двигатели с паспортными данными",
         responses=problem_responses(400, 401, 422, 503))
def list_models(request: Request, make: str | None = None, model: str | None = None,
                year: Annotated[int | None, Query(ge=1950, le=2100)] = None,
                who: Principal = Depends(user_principal)) -> ModelList:
    names = [name for name, _ in request.query_params.multi_items()]
    unknown = sorted(set(names) - MODEL_PARAMS)
    if unknown:  # ?yaer=2020 must not silently return the whole catalogue
        raise ProblemError(400, "unknown_field", "В запросе есть неизвестный параметр.",
                           errors=[{"field": n, "code": "extra_forbidden"} for n in unknown])
    repeated = sorted({n for n in names if names.count(n) > 1})
    if repeated:
        raise ProblemError(400, "bad_request", "Параметр указан несколько раз.",
                           errors=[{"field": n, "code": "repeated"} for n in repeated])
    # Case-insensitive exact match; the engine is chosen from the answer (each item is one
    # engine), then its model_id goes into POST /v1/vehicles.
    where, args = [], []
    for column, value in (("make", make), ("model", model)):
        if value is not None:
            where.append(f"lower({column}) = lower(%s)")
            args.append(value.strip())
    if year is not None:
        where.append("year = %s")
        args.append(year)
    sql = (f"SELECT {MODEL_COLUMNS} FROM vehicle_models"
           + (" WHERE " + " AND ".join(where) if where else "")
           + " ORDER BY make, model, year, engine")
    rows = request.app.state.db.run(lambda conn: conn.execute(sql, args).fetchall())
    log.info("models_listed", extra={"count": len(rows)})
    return ModelList(models=[_model(r) for r in rows])


# --- profiles ------------------------------------------------------------------------------

class VehicleCreate(BaseModel):
    """model_id (catalogue, optionally with corrected fields) or all three car fields."""
    model_config = ConfigDict(extra="forbid", json_schema_extra={"anyOf": [
        {"required": ["model_id"]},
        {"required": list(CAR_FIELDS)}]})
    model_id: UuidIn = None
    label: Label = None
    fuel_type: FuelType = None
    tank_l: Tank = None
    consumption_l_per_100km: Consumption = None


class VehiclePatch(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"minProperties": 1})
    label: Label = None
    fuel_type: FuelType = None
    tank_l: Tank = None
    consumption_l_per_100km: Consumption = None


class Vehicle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vehicle_id: Uuid
    model_id: Uuid | None
    label: str | None
    source: Source
    fuel_type: FuelType
    tank_l: Annotated[float, Field(gt=0, le=500, description="Литры, объём бака.")]
    consumption_l_per_100km: Annotated[float, Field(gt=0, le=100, description="Литры на 100 км.")]


COLUMNS = "vehicle_id, model_id, label, source, fuel_type, tank_l, consumption_l_per_100km"


def _row(row) -> Vehicle:
    vid, mid, label, source, fuel, tank, cons = row
    # Decimal → JSON number without losing the value the driver typed.
    return Vehicle(vehicle_id=vid, model_id=mid, label=label, source=source, fuel_type=fuel,
                   tank_l=float(tank), consumption_l_per_100km=float(cons))


def _source(model_row, values: dict) -> Source:
    """catalog while the car fields equal the modification, catalog_edited once they differ."""
    if model_row is None:
        return "manual"
    _, fuel, tank, cons = model_row
    same = (values["fuel_type"] == fuel and Decimal(values["tank_l"]) == tank
            and Decimal(values["consumption_l_per_100km"]) == cons)
    return "catalog" if same else "catalog_edited"


def _model_car(conn, model_id):
    return conn.execute("SELECT model_id, fuel_type, tank_l, consumption_l_per_100km"
                        " FROM vehicle_models WHERE model_id = %s", (model_id,)).fetchone()


@app.post("/v1/vehicles", status_code=201, response_model=Vehicle, tags=["vehicle"],
          summary="Создать профиль: из справочника (можно с поправками) или вручную",
          responses=problem_responses(400, 401, 404, 422, 503))
def create_vehicle(body: VehicleCreate, request: Request,
                   who: Principal = Depends(user_principal)) -> Vehicle:
    sent = body.model_fields_set
    if "model_id" not in sent and not set(CAR_FIELDS) <= sent:
        raise _invalid("Выберите модификацию (model_id) или введите тип топлива, бак и расход.",
                       "body", "model_or_manual_required")
    vid = uuid.uuid4()

    def work(conn):
        model_row = None
        values = {f: getattr(body, f) for f in CAR_FIELDS if f in sent}
        if "model_id" in sent:
            model_row = _model_car(conn, body.model_id)
            if model_row is None:
                raise MODEL_NOT_FOUND
            catalog = dict(zip(CAR_FIELDS, model_row[1:]))
            values = {**catalog, **values}  # the driver's corrections win
        source = _source(model_row, values)
        return source, conn.execute(
            f"INSERT INTO vehicles (vehicle_id, owner_sub, model_id, label, source, fuel_type,"
            f" tank_l, consumption_l_per_100km) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
            f" RETURNING {COLUMNS}",
            (vid, who.sub, body.model_id if model_row else None, body.label, source,
             values["fuel_type"], values["tank_l"], values["consumption_l_per_100km"])).fetchone()

    source, row = request.app.state.db.run(work)
    log.info("vehicle_created", extra={"vehicle_id": str(vid), "reason": source})
    return _row(row)


def _owned(conn, vid: uuid.UUID, owner: str, *, lock: bool = False):
    row = conn.execute(f"SELECT owner_sub, {COLUMNS} FROM vehicles WHERE vehicle_id = %s"
                       + (" FOR UPDATE" if lock else ""), (vid,)).fetchone()
    if row is None:
        raise NOT_FOUND
    if row[0] != owner:
        # Same answer as "does not exist"; the reason is only in the log.
        log.warning("owner_mismatch", extra={"vehicle_id": str(vid)})
        raise NOT_FOUND
    return row[1:]


def _vehicle_uuid(vehicle_id: str) -> uuid.UUID:
    # Same format as in bodies (common.v1.json Uuid: lower-case, hyphens). The contract has
    # no 400 for GET, so an id in another spelling names no profile: 404 vehicle_not_found,
    # the same answer as for an unknown id, for GET and PATCH alike. Nothing is read or
    # written for it.
    if not UUID_RE.fullmatch(vehicle_id):
        raise NOT_FOUND
    return uuid.UUID(vehicle_id)


VehicleIdPath = Annotated[str, WithJsonSchema(UUID_SCHEMA)]


@app.get("/v1/vehicles/{vehicle_id}", response_model=Vehicle, tags=["vehicle"],
         summary="Профиль владельца; чужой или несуществующий — 404",
         responses=problem_responses(401, 404, 503))
def get_vehicle(vehicle_id: VehicleIdPath, request: Request,
                who: Principal = Depends(user_principal)) -> Vehicle:
    vid = _vehicle_uuid(vehicle_id)
    return _row(request.app.state.db.run(lambda conn: _owned(conn, vid, who.sub)))


@app.patch("/v1/vehicles/{vehicle_id}", response_model=Vehicle, tags=["vehicle"],
           summary="Исправить профиль владельца; чужой — 404",
           responses=problem_responses(400, 401, 404, 422, 503))
def patch_vehicle(vehicle_id: VehicleIdPath, body: VehiclePatch, request: Request,
                  who: Principal = Depends(user_principal)) -> Vehicle:
    vid = _vehicle_uuid(vehicle_id)
    sent = body.model_fields_set
    if not sent:
        raise _invalid("Укажите хотя бы одно поле для исправления.", "body", "empty_patch")

    def work(conn):
        current = _owned(conn, vid, who.sub, lock=True)
        _, model_id, label, _, fuel, tank, cons = current
        values = {"fuel_type": fuel, "tank_l": tank, "consumption_l_per_100km": cons}
        values.update({f: getattr(body, f) for f in CAR_FIELDS if f in sent})
        label = body.label if "label" in sent else label
        source = _source(_model_car(conn, model_id) if model_id else None, values)
        return conn.execute(
            f"UPDATE vehicles SET label = %s, source = %s, fuel_type = %s, tank_l = %s,"
            f" consumption_l_per_100km = %s, updated_at = now() WHERE vehicle_id = %s"
            f" RETURNING {COLUMNS}",
            (label, source, values["fuel_type"], values["tank_l"],
             values["consumption_l_per_100km"], vid)).fetchone()

    row = request.app.state.db.run(work)
    log.info("vehicle_updated", extra={"vehicle_id": str(vid), "reason": row[3]})
    return _row(row)


# --- range ---------------------------------------------------------------------------------

class FuelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fuel_l: json_number(ge=0, description="Литры.") = None
    fuel_pct: json_number(ge=0, le=100, description="Проценты бака 0–100.") = None
    full_tank: Annotated[Literal[True], BeforeValidator(_json_true)] = None

    @model_validator(mode="after")
    def exactly_one(self):
        if len(self.model_fields_set) != 1:
            # Litres and percent together (or nothing) is a conflict of units, not a format
            # error: 422 per rest.md ("два способа ввода топлива").
            raise PydanticCustomError("fuel_input_conflict",
                                      "Give exactly one of fuel_l, fuel_pct, full_tank")
        return self


class RangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={
        "description": "Либо vehicle_id (проверка владельца), либо параметры автомобиля вместе "
                       "с fuel_type.",
        "oneOf": [
            {"required": ["vehicle_id"],
             "properties": {"fuel_type": False, "tank_l": False, "consumption_l_per_100km": False}},
            {"required": list(CAR_FIELDS), "properties": {"vehicle_id": False}}]})
    vehicle_id: UuidIn = None
    reserve_l: json_number(ge=0, description="Литры резерва.")
    fuel: Annotated[FuelIn, WithJsonSchema(FUEL_INPUT_SCHEMA)]
    distances_m: list[json_number(ge=0, description="Метры по дороге.")]
    fuel_type: FuelType = None
    tank_l: Tank = None
    consumption_l_per_100km: Consumption = None

    @model_validator(mode="after")
    def profile_or_parameters(self):
        car = set(CAR_FIELDS) & self.model_fields_set
        if "vehicle_id" in self.model_fields_set and car:
            raise PydanticCustomError("vehicle_input_conflict",
                                      "Give vehicle_id or the car parameters, not both")
        if "vehicle_id" not in self.model_fields_set and car != set(CAR_FIELDS):
            raise PydanticCustomError("vehicle_input_missing",
                                      "Give vehicle_id or fuel_type, tank_l and consumption")
        return self


class Arrival(BaseModel):
    model_config = ConfigDict(extra="forbid")
    distance_m: Annotated[float, Field(ge=0, description="Метры.")]
    fuel_at_arrival_l: Annotated[float, Field(description="Литры, может быть < 0.")]
    reachable: bool


class Display(BaseModel):
    model_config = ConfigDict(extra="forbid")
    range: Annotated[str, Field(description="Округлено только для показа.")]


class RangeVehicle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    vehicle_id: Uuid | None
    fuel_type: FuelType
    tank_l: Annotated[float, Field(gt=0, description="Литры, объём бака.")]
    consumption_l_per_100km: Annotated[float, Field(gt=0, description="Литры на 100 км.")]


class RangeOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fuel_l: Annotated[float, Field(description="Литры.")]
    available_l: Annotated[float, Field(ge=0, description="Литры сверх резерва.")]
    range_m: Annotated[float, Field(ge=0, description="Метры запаса с резервом.")]
    arrivals: list[Arrival]
    estimate: Literal[True]
    display: Display
    vehicle: RangeVehicle


def compute_range(tank_l, consumption, reserve_l, fuel: FuelIn, distances) -> dict:
    """Exact arithmetic on Fractions; returns Fractions (no rounding here)."""
    tank, cons, reserve = Fraction(tank_l), Fraction(consumption), Fraction(reserve_l)
    if "full_tank" in fuel.model_fields_set:
        fuel_l = tank
    elif "fuel_pct" in fuel.model_fields_set:
        fuel_l = tank * Fraction(fuel.fuel_pct) / 100
    else:
        fuel_l = Fraction(fuel.fuel_l)
        if fuel_l > tank:
            raise _invalid("Остаток топлива больше объёма бака.", "fuel.fuel_l", "exceeds_tank")
    available = max(Fraction(0), fuel_l - reserve)
    arrivals = []
    for d in distances:
        at_arrival = fuel_l - Fraction(d) * cons / M_PER_100KM
        arrivals.append((Fraction(d), at_arrival, at_arrival >= reserve))
    return {"fuel_l": fuel_l, "available_l": available,
            "range_m": available * M_PER_100KM / cons, "arrivals": arrivals}


def display_km(range_m: Fraction) -> str:
    km = range_m / 1000
    return f"≈{int(km + Fraction(1, 2))} км"  # half up, for showing only


def range_caller(request: Request, _user=Depends(user_bearer_scheme),
                 _service=Depends(service_bearer_scheme)) -> tuple[Principal, str | None]:
    # Both schemes are listed only for OpenAPI (security: userBearer OR serviceBearer).
    return user_or_service_principal(request)


@app.post("/v1/range", response_model=RangeOut, tags=["vehicle", "internal"],
          summary="Запас хода и остаток при прибытии",
          responses=problem_responses(400, 401, 403, 404, 422, 503))
def range_(body: RangeIn, request: Request,
           caller: tuple[Principal, str | None] = Depends(range_caller)) -> RangeOut:
    principal, owner = caller
    db = request.app.state.db
    if "vehicle_id" in body.model_fields_set:
        if owner is None:  # a service token acting for itself cannot read a profile
            raise ProblemError(400, "on_behalf_of_required",
                               "Для vehicle_id во внутреннем вызове нужен X-On-Behalf-Of.")
        vid = body.vehicle_id
        row = db.run(lambda conn: _owned(conn, vid, owner))
        _, _, _, _, fuel_type, tank, cons = row
        vehicle_id = vid
    else:
        # Explicit parameters need no stored data, but the contract keeps the MVP rule:
        # vehicle_db down → 503, the same answer planner gets for a profile.
        db.run(lambda conn: conn.execute("SELECT 1").fetchone())
        fuel_type, tank, cons, vehicle_id = (body.fuel_type, body.tank_l,
                                             body.consumption_l_per_100km, None)
    r = compute_range(tank, cons, body.reserve_l, body.fuel, body.distances_m)
    log.info("range_computed", extra={
        "vehicle_id": str(vehicle_id) if vehicle_id else None,
        "caller": principal.sub if principal.kind == "service" else "user",
        "count": len(r["arrivals"])})
    return RangeOut(
        fuel_l=float(r["fuel_l"]), available_l=float(r["available_l"]),
        range_m=float(r["range_m"]),
        arrivals=[Arrival(distance_m=float(d), fuel_at_arrival_l=float(f), reachable=ok)
                  for d, f, ok in r["arrivals"]],
        estimate=True, display=Display(range=display_km(r["range_m"])),
        vehicle=RangeVehicle(vehicle_id=vehicle_id, fuel_type=fuel_type, tank_l=float(tank),
                             consumption_l_per_100km=float(cons)))

"""vehicle service, B1 skeleton built from the platform template.

Only the owner-scoped profile resource is implemented here (manual input):
POST /v1/vehicles and GET /v1/vehicles/{vehicle_id}. The model catalogue, PATCH and
POST /v1/range belong to B3 (#4) and are intentionally absent.
"""
from __future__ import annotations

import logging
import uuid
from typing import Annotated, Literal

from fastapi import Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from frp_platform.app import create_app
from frp_platform.auth import Principal, user_principal
from frp_platform.config import Settings
from frp_platform.errors import ProblemError, problem_responses
from frp_platform.types import JsonNumber

log = logging.getLogger("vehicle")
settings = Settings.from_env(needs_database=True)
app = create_app(settings, title="vehicle · профиль авто и запас хода (B1 skeleton)",
                 not_found_code="vehicle_not_found")

FuelType = Literal["petrol", "diesel", "lpg", "cng", "electric"]


class VehicleCreate(BaseModel):
    # Manual input. Unknown fields (including owner_id) are rejected with 400.
    model_config = ConfigDict(extra="forbid")
    label: Annotated[str, Field(max_length=80)] | None = None
    fuel_type: FuelType
    tank_l: Annotated[JsonNumber, Field(gt=0, le=500, allow_inf_nan=False)]
    consumption_l_per_100km: Annotated[JsonNumber, Field(gt=0, le=100, allow_inf_nan=False)]


class Vehicle(BaseModel):
    vehicle_id: uuid.UUID
    model_id: uuid.UUID | None
    label: str | None
    source: Literal["catalog", "manual", "catalog_edited"]
    fuel_type: FuelType
    tank_l: float
    consumption_l_per_100km: float


COLUMNS = "vehicle_id, model_id, label, source, fuel_type, tank_l, consumption_l_per_100km"


def _row(row) -> Vehicle:
    vid, mid, label, source, fuel, tank, cons = row
    # Decimal → JSON number without losing the value the driver typed.
    return Vehicle(vehicle_id=vid, model_id=mid, label=label, source=source, fuel_type=fuel,
                   tank_l=float(tank), consumption_l_per_100km=float(cons))


NOT_FOUND = ProblemError(404, "vehicle_not_found", "Профиль автомобиля не найден.")


# Contract also lists 404 (unknown model_id): model_id arrives with the catalogue in B3, so
# in B1 a model_id field is an unknown field (400) and 404 cannot happen.
@app.post("/v1/vehicles", status_code=201, response_model=Vehicle, tags=["vehicles"],
          summary="Создать профиль (ручной ввод, B1)",
          responses=problem_responses(400, 401, 422, 503))
def create_vehicle(body: VehicleCreate, request: Request,
                   who: Principal = Depends(user_principal)) -> Vehicle:
    vid = uuid.uuid4()
    row = request.app.state.db.run(lambda conn: conn.execute(
        f"INSERT INTO vehicles (vehicle_id, owner_sub, label, source, fuel_type, tank_l,"
        f" consumption_l_per_100km) VALUES (%s, %s, %s, 'manual', %s, %s, %s)"
        f" RETURNING {COLUMNS}",
        (vid, who.sub, body.label, body.fuel_type, body.tank_l,
         body.consumption_l_per_100km)).fetchone())
    log.info("vehicle_created", extra={"vehicle_id": str(vid)})
    return _row(row)


@app.get("/v1/vehicles/{vehicle_id}", response_model=Vehicle, tags=["vehicles"],
         summary="Профиль владельца; чужой или несуществующий — 404",
         responses=problem_responses(401, 404, 503))
def get_vehicle(vehicle_id: str, request: Request,
                who: Principal = Depends(user_principal)) -> Vehicle:
    try:
        vid = uuid.UUID(vehicle_id)
    except ValueError:
        raise NOT_FOUND
    row = request.app.state.db.run(lambda conn: conn.execute(
        f"SELECT owner_sub, {COLUMNS} FROM vehicles WHERE vehicle_id = %s", (vid,)).fetchone())
    if row is None:
        raise NOT_FOUND
    if row[0] != who.sub:
        # Same answer as "does not exist"; the reason is only in the log.
        log.warning("owner_mismatch", extra={"vehicle_id": str(vid)})
        raise NOT_FOUND
    return _row(row[1:])

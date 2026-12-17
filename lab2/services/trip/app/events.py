"""Events of the trip service (B6, #7): the StopMissed.v1 snapshot trip publishes and the
PlanReady.v1 answer it consumes. Schemas: lab2/contracts/events/*.schema.json.

PlanReadyIn mirrors PlanReady.v1.schema.json (additionalProperties=false everywhere, the
status rules of its allOf). A message that does not pass — not JSON, another event_type or
version, a missing field — is rejected to trip.plan_ready.v1.dlq, never guessed at
(contracts/README.md, section 1). The e2e test also validates every event on the wire with the
JSON Schema itself.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

UUID_RE = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
DT_RE = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$"
Uuid = Annotated[str, Field(pattern=UUID_RE)]
DateTimeText = Annotated[str, Field(pattern=DT_RE)]
Num = float  # strict below: model_config strict=True refuses strings and booleans
NO_SUITABLE = Literal["no_stations_in_corridor", "no_matching_fuel", "all_beyond_range",
                      "all_exceed_detour", "all_closed_at_arrival", "mixed"]
FAILED = Literal["routing_timeout", "routing_error", "catalog_timeout", "catalog_error",
                 "vehicle_timeout", "vehicle_error", "partial_dependency_timeout",
                 "partial_dependency_failure", "no_route", "attempts_exhausted"]
STRICT = ConfigDict(extra="forbid", strict=True)


class Location(BaseModel):
    model_config = STRICT
    lat: Annotated[Num, Field(ge=-90, le=90)]
    lon: Annotated[Num, Field(ge=-180, le=180)]


class CandidateIn(BaseModel):
    model_config = STRICT
    rank: Annotated[StrictInt, Field(ge=1)]
    station_id: str
    name: str
    location: Location
    offset_along_route_m: Annotated[Num, Field(ge=0)]
    distance_to_station_m: Annotated[Num, Field(ge=0)]
    arrival_at: DateTimeText
    timezone: str
    hours_status: Literal["open", "unknown"]
    hours_text: Annotated[str, Field(min_length=1)]
    fuel_at_arrival_l: Annotated[Num, Field(ge=0)]
    detour_s: Num
    warnings: list[str]
    explanation: Annotated[str, Field(min_length=1)]

    @model_validator(mode="after")
    def unknown_has_warning(self):
        if self.hours_status == "unknown" and "hours_unknown" not in self.warnings:
            raise ValueError("hours_unknown warning required")
        return self


class ExcludedIn(BaseModel):
    model_config = STRICT
    station_id: str
    reasons: Annotated[list[Literal["fuel_type_mismatch", "below_reserve_at_arrival",
                                    "detour_exceeds_limit", "closed_at_arrival",
                                    "behind_position"]], Field(min_length=1)]
    offset_along_route_m: Annotated[Num, Field(ge=0)]
    distance_to_station_m: Num = None
    fuel_at_arrival_l: Num = None
    explanation: str = None


class RouteIn(BaseModel):
    model_config = STRICT
    geometry_polyline: Annotated[str, Field(min_length=2)]
    distance_m: Annotated[Num, Field(ge=0)]
    duration_s: Annotated[Num, Field(ge=0)]


class ResultIn(BaseModel):
    model_config = STRICT
    plan_status: Literal["reachable_without_stop", "stop_required", "no_suitable_stations"]
    fuel_l: Num
    reserve_l: Annotated[Num, Field(ge=0)]
    range_m: Annotated[Num, Field(ge=0)]
    route: RouteIn
    candidates: list[CandidateIn]
    excluded: list[ExcludedIn]
    unchecked_station_ids: list[str]


class ReasonIn(BaseModel):
    model_config = STRICT
    code: str
    message: Annotated[str, Field(min_length=1)]


class PlanReadyIn(BaseModel):
    model_config = STRICT
    event_id: Uuid
    event_type: Literal["PlanReady.v1"]
    occurred_at: DateTimeText
    trip_id: Uuid
    route_version: Annotated[StrictInt, Field(ge=1)]
    request_id: Uuid
    causation_event_id: Uuid
    attempt: Annotated[StrictInt, Field(ge=1, le=3)]
    status: Literal["ready", "no_suitable_stations", "failed"]
    completeness: Literal["complete", "partial"] | None
    plan_id: Uuid | None
    result: ResultIn | None
    reason: ReasonIn | None

    @model_validator(mode="after")
    def status_rules(self):
        r = self.result
        if self.status == "ready":
            if self.completeness is None or self.plan_id is None or r is None or self.reason is not None:
                raise ValueError("ready: completeness, plan_id, result, no reason")
            if r.plan_status not in ("reachable_without_stop", "stop_required"):
                raise ValueError("ready: plan_status")
            if (r.plan_status == "stop_required" or self.completeness == "partial") and not r.candidates:
                raise ValueError("ready: a candidate is required")
        elif self.status == "no_suitable_stations":
            if self.completeness != "complete" or self.plan_id is None or r is None \
                    or r.plan_status != "no_suitable_stations" or r.candidates or self.reason is None \
                    or self.reason.code not in NO_SUITABLE.__args__:
                raise ValueError("no_suitable_stations rules")
        else:
            if self.completeness is not None or self.plan_id is not None or r is not None \
                    or self.reason is None or self.reason.code not in FAILED.__args__:
                raise ValueError("failed rules")
        return self


def stop_missed(*, trip_id: str, route_version: int, request_id: str, owner_sub: str,
                trigger: str, missed_station_id: str | None, source_plan_id: str,
                behind_station_ids: list[str], position: dict, fuel_l: float, fuel_source: str,
                destination: dict, remaining_m: float, constraints: dict, now: datetime) -> dict:
    """The snapshot planner recalculates from (StopMissed.v1.schema.json)."""
    rid = request_id if request_id and re.fullmatch(UUID_RE, request_id) else str(uuid.uuid4())
    return {
        "event_id": str(uuid.uuid4()), "event_type": "StopMissed.v1",
        "occurred_at": now.isoformat(timespec="seconds"), "trip_id": trip_id,
        "route_version": route_version, "request_id": rid, "owner_sub": owner_sub,
        "trigger": trigger, "missed_station_id": missed_station_id,
        "source_plan_id": source_plan_id, "behind_station_ids": behind_station_ids,
        "position": position, "fuel": {"fuel_l": fuel_l, "source": fuel_source},
        "destination": destination, "remaining_route_distance_m": max(0.0, remaining_m),
        "constraints": constraints,
    }

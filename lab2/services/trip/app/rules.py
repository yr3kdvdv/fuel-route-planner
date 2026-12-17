"""GPS rules of the trip service (B6, #7): noise filter, missed stop, off-route, fuel estimate.
Pure: no network, no database. Rules from lab2/docs/architecture.md, section 5.

Noise (the point is stored for the journal but takes no part in the rules):
  * accuracy_m > 50;
  * recorded_at not later than the last accepted point (repeat or reordering);
  * a jump faster than 200 km/h from the last accepted point;
  * along_m more than 300 m behind the last accepted point (projection jumped back).

Missed stop: K = 2 accepted points in a row, each with along_m ≥ station_offset_m + 500 and
cross_track_m ≤ 100, and no visit (no accepted point within 150 m of the station at < 5 km/h).
Two points, so that one wrong projection cannot start a recalculation.

Off route: 2 accepted points in a row with cross_track_m > 150. It wins over a miss: such a
point cannot count for the miss (it needs cross_track_m ≤ 100). No event is published — a
recalculation from the old route would be wrong; the driver asks for a new plan. A point within
150 m of the watched station is not a deviation: stations stand on spurs (st-node-170 is 200 m
from the road), and a driver who pulls in to refuel must not be sent off route (found by the
visit test; a refinement of section 5, which does not mention this case).

Which station is watched: the selected one in `active`; `watch_station_id` (the nearest
candidate ahead of the last applied plan) in `awaiting_selection`, `replanning` and
`replan_failed`. No station is watched in other statuses (for example `active` without a
selection: the plan reaches the destination without a stop).

Fuel estimate: fuel_base_l − (along_m − fuel_base_along_m) / 1000 × consumption / 100. The base
is the plan's fuel for v1, `result.fuel_l` of the applied PlanReady later, or the driver's
manual value at the point where it was given.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime

from .geo import Line, distance_m

ACCURACY_MAX_M = 50.0
SPEED_MAX_KMH = 200.0
BACKTRACK_MAX_M = 300.0
MISS_AFTER_M = 500.0
MISS_CROSS_MAX_M = 100.0
MISS_POINTS = 2
OFF_ROUTE_CROSS_M = 150.0
OFF_ROUTE_POINTS = 2
VISIT_RADIUS_M = 150.0
VISIT_SPEED_KMH = 5.0
WATCH_STATUSES = ("awaiting_selection", "replanning", "replan_failed")
OFF_ROUTE_STATUSES = ("active", "awaiting_selection", "replanning", "replan_failed")


@dataclass(frozen=True)
class Station:
    station_id: str
    offset_m: float
    candidate: bool
    location: tuple[float, float] | None  # (lat, lon); excluded stations of PlanReady have none


@dataclass(frozen=True)
class Point:
    lat: float
    lon: float
    accuracy_m: float
    recorded_at: datetime


@dataclass(frozen=True)
class Last:
    lat: float
    lon: float
    recorded_at: datetime
    along_m: float


@dataclass(frozen=True)
class State:
    status: str
    stations: tuple[Station, ...]
    selected_station_id: str | None
    watch_station_id: str | None
    miss_counter: int = 0
    off_counter: int = 0
    visited_station_id: str | None = None
    last: Last | None = None
    behind_station_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Step:
    result: str                      # accepted | noise
    noise_reason: str | None
    along_m: float
    cross_track_m: float
    state: State                     # counters after the point
    trigger: str | None = None       # None | "miss" | "off_route"
    missed_station_id: str | None = None
    behind_station_ids: tuple[str, ...] = field(default_factory=tuple)
    next_watch_station_id: str | None = None


def tracked_station(st: State) -> str | None:
    if st.status == "active":
        return st.selected_station_id
    if st.status in WATCH_STATUSES:
        return st.watch_station_id
    return None


def _station(st: State, sid: str | None) -> Station | None:
    return next((s for s in st.stations if s.station_id == sid), None)


def speed_kmh(a: Last, p: Point) -> float | None:
    dt = (p.recorded_at - a.recorded_at).total_seconds()
    if dt <= 0:
        return None
    return distance_m((a.lat, a.lon), (p.lat, p.lon)) / dt * 3.6


def next_watch(stations, along_m: float, skip: set[str]) -> str | None:
    """Nearest candidate ahead: the smallest offset_m > along_m, ties by id."""
    ahead = [s for s in stations if s.candidate and s.offset_m > along_m and s.station_id not in skip]
    return min(ahead, key=lambda s: (s.offset_m, s.station_id)).station_id if ahead else None


def behind(stations, along_m: float) -> list[str]:
    """Every station of the applied plan (candidates and excluded) with offset < along_m."""
    return sorted(s.station_id for s in stations if s.offset_m < along_m)


def step(st: State, p: Point, line: Line) -> Step:
    proj = line.project(p.lat, p.lon, st.last.along_m if st.last else None)
    along, cross = proj.along_m, proj.cross_track_m

    def noise(reason: str) -> Step:
        return Step("noise", reason, along, cross, st)

    if p.accuracy_m > ACCURACY_MAX_M:
        return noise("accuracy")
    speed = None
    if st.last is not None:
        if p.recorded_at <= st.last.recorded_at:
            return noise("order")
        speed = speed_kmh(st.last, p)
        if speed is not None and speed > SPEED_MAX_KMH:
            return noise("speed")
        if along < st.last.along_m - BACKTRACK_MAX_M:
            return noise("backtrack")

    last = Last(p.lat, p.lon, p.recorded_at, along)
    tracked = tracked_station(st)
    station = _station(st, tracked)
    visited = st.visited_station_id
    at_station = bool(station and station.location
                      and distance_m((p.lat, p.lon), station.location) <= VISIT_RADIUS_M)
    if at_station and speed is not None and speed < VISIT_SPEED_KMH:
        visited = station.station_id  # the driver stopped at the station: no miss for it

    off = (st.off_counter + 1 if st.status in OFF_ROUTE_STATUSES and cross > OFF_ROUTE_CROSS_M
           and not at_station else 0)
    if off >= OFF_ROUTE_POINTS:
        new = replace(st, last=last, off_counter=0, miss_counter=0, visited_station_id=visited)
        return Step("accepted", None, along, cross, new, trigger="off_route")

    miss = 0
    if station is not None and visited != station.station_id:
        if along >= station.offset_m + MISS_AFTER_M and cross <= MISS_CROSS_MAX_M:
            miss = st.miss_counter + 1
    if miss >= MISS_POINTS:
        gone = behind(st.stations, along)
        skip = set(gone) | {station.station_id}
        nxt = next_watch(st.stations, along, skip)
        new = replace(st, last=last, off_counter=0, miss_counter=0, visited_station_id=None,
                      watch_station_id=nxt, selected_station_id=None)
        return Step("accepted", None, along, cross, new, trigger="miss",
                    missed_station_id=station.station_id,
                    behind_station_ids=tuple(sorted(skip)), next_watch_station_id=nxt)
    new = replace(st, last=last, off_counter=off, miss_counter=miss, visited_station_id=visited)
    return Step("accepted", None, along, cross, new)


def fuel_estimate(base_l: float, base_along_m: float, along_m: float, consumption: float) -> float:
    """Litres, an estimate: never below 0 on the screen (the contract field is ≥ 0)."""
    value = base_l - (along_m - base_along_m) / 1000 * consumption / 100
    return max(0.0, round(value, 6))

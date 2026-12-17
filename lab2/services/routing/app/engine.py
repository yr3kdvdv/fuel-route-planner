"""One routing contract, two adapters (B4, #5).

`Engine.route(points)` returns the road route through the given points in order:
total metres, total seconds, one Leg per pair of neighbouring points and a GeoJSON
geometry. A route through a station is the route (origin, station, destination): its first
leg is "to the station", its total is "via the station". Nothing here is rounded.

Three different failures, never mixed up:
* NoRoute       - the engine answered: no road path, or a point is too far from any road
                  (outside the graph). The caller gets 404/422 no_route or status no_route.
* EngineError   - the engine is down or answered something unusable (502 osrm_error).
* EngineTimeout - the engine did not answer within the time limit (504 osrm_timeout).

Adapters:
* FixtureEngine - fixed graph from a JSON file, Dijkstra by duration. No network, no OSRM;
                  used by make test. Its numbers are synthetic, not real roads.
* OsrmEngine    - local OSRM HTTP API (/route/v1/{profile}/...). Used in compose and in the
                  separate run against a real graph (lab2/docs/routing-graph.md).
"""
from __future__ import annotations

import asyncio
import heapq
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Sequence

import httpx

LatLon = tuple[float, float]  # (lat, lon), WGS 84 degrees
EARTH_RADIUS_M = 6_371_008.8  # mean Earth radius (IUGG), used only for snapping distances


class NoRoute(Exception):
    def __init__(self, reason: str):  # "no_path" | "off_graph"
        super().__init__(reason)
        self.reason = reason


class EngineError(Exception):
    pass


class EngineTimeout(Exception):
    pass


@dataclass(frozen=True)
class Leg:
    distance_m: float
    duration_s: float


@dataclass(frozen=True)
class Route:
    distance_m: float
    duration_s: float
    legs: tuple[Leg, ...]
    geometry: list[list[float]]  # [[lon, lat], ...], at least two points


class Engine(Protocol):
    name: str

    async def route(self, points: Sequence[LatLon]) -> Route: ...

    def ping(self) -> bool: ...


def haversine_m(a: LatLon, b: LatLon) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))


def _metric(value) -> float:
    """A metre or second value from the engine: a finite JSON number >= 0, else the body is
    unusable (the contract has minimum 0 on every distance and duration)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EngineError("unexpected_osrm_body: not a number")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise EngineError("unexpected_osrm_body: out of range")
    return value


def _engine_code(body) -> str | None:
    """OSRM's `code` only if it is a string. Anything else ({"code": []}, {"code": {}},
    a list body) is "no usable code": an engine error, never a set lookup that raises
    TypeError (unhashable) and turns into 500 or a crashed /ready."""
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None


def _two_points(coords: list[list[float]]) -> list[list[float]]:
    # GeoJSON LineString needs two positions; a zero-length route has one.
    return coords if len(coords) >= 2 else (coords * 2 if coords else coords)


# --- fixed data -----------------------------------------------------------------------------

class FixtureEngine:
    """Deterministic graph from JSON: nodes {id: {lat, lon}}, edges with given metres and
    seconds (not derived from coordinates), `oneway` for one-way roads. A point is snapped to
    the nearest node; farther than max_snap_m means "outside the graph" (no_route).
    Shortest path by duration, ties broken by distance, then node id (stable answers)."""

    name = "fixture"

    def __init__(self, path: str | Path, max_snap_m: float):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.nodes: dict[str, LatLon] = {k: (v["lat"], v["lon"]) for k, v in data["nodes"].items()}
        self.adj: dict[str, list[tuple[str, float, float]]] = {k: [] for k in self.nodes}
        for e in data["edges"]:
            self.adj[e["from"]].append((e["to"], float(e["distance_m"]), float(e["duration_s"])))
            if not e.get("oneway", False):
                self.adj[e["to"]].append((e["from"], float(e["distance_m"]), float(e["duration_s"])))
        self.max_snap_m = max_snap_m

    def ping(self) -> bool:
        return True

    def _snap(self, p: LatLon) -> str:
        best = min(self.nodes, key=lambda k: (haversine_m(p, self.nodes[k]), k))
        if haversine_m(p, self.nodes[best]) > self.max_snap_m:
            raise NoRoute("off_graph")
        return best

    def _leg(self, src: str, dst: str) -> tuple[float, float, list[str]]:
        queue = [(0.0, 0.0, src, [src])]
        done: set[str] = set()
        while queue:
            dur, dist, node, path = heapq.heappop(queue)
            if node == dst:
                return dist, dur, path
            if node in done:
                continue
            done.add(node)
            for nxt, d_m, d_s in self.adj[node]:
                if nxt not in done:
                    heapq.heappush(queue, (dur + d_s, dist + d_m, nxt, path + [nxt]))
        raise NoRoute("no_path")

    async def route(self, points: Sequence[LatLon]) -> Route:
        ids = [self._snap(p) for p in points]
        legs, coords = [], []
        for a, b in zip(ids, ids[1:]):
            dist, dur, path = self._leg(a, b)
            legs.append(Leg(dist, dur))
            part = [[self.nodes[n][1], self.nodes[n][0]] for n in path]
            coords += part[1:] if coords else part
        return Route(sum(l.distance_m for l in legs), sum(l.duration_s for l in legs),
                     tuple(legs), _two_points(coords))


# --- OSRM -----------------------------------------------------------------------------------

class OsrmEngine:
    """Local OSRM: GET {base}/route/v1/{profile}/{lon,lat;lon,lat;...}.

    OSRM answers in metres and seconds (floats). `waypoints[i].distance` is how far OSRM had
    to move the point to the nearest road; more than max_snap_m is treated as outside the
    graph, otherwise a point in another country would be silently snapped to the border.
    The whole call, connect included, is limited by timeout_s (asyncio.wait_for), because
    httpx limits each phase separately."""

    name = "osrm"
    NO_ROUTE_CODES = {"NoRoute", "NoSegment"}
    PING_OK = {(200, "Ok"), (400, "NoSegment")}

    def __init__(self, base_url: str, *, profile: str = "driving", timeout_s: float = 2.5,
                 max_snap_m: float = 1000.0, ping_timeout_s: float = 1.0):
        self.base = base_url.rstrip("/")
        self.profile, self.timeout_s, self.max_snap_m = profile, timeout_s, max_snap_m
        self.ping_timeout_s = ping_timeout_s
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:  # created inside the running event loop
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_s),
                limits=httpx.Limits(max_connections=32, max_keepalive_connections=32))
        return self._client

    def url(self, points: Sequence[LatLon]) -> str:
        coords = ";".join(f"{lon!r},{lat!r}" for lat, lon in points)
        return f"{self.base}/route/v1/{self.profile}/{coords}"

    async def route(self, points: Sequence[LatLon]) -> Route:
        params = {"overview": "full", "geometries": "geojson", "steps": "false"}
        try:
            resp = await asyncio.wait_for(self._http().get(self.url(points), params=params),
                                          self.timeout_s)
        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise EngineTimeout() from exc
        except httpx.HTTPError as exc:  # connection refused, reset, DNS
            raise EngineError(type(exc).__name__) from exc
        try:
            body = resp.json()
        except ValueError as exc:
            raise EngineError(f"http_{resp.status_code}_not_json") from exc
        code = _engine_code(body)
        if code in self.NO_ROUTE_CODES:
            raise NoRoute("off_graph" if code == "NoSegment" else "no_path")
        if resp.status_code != 200 or code != "Ok":
            raise EngineError(f"http_{resp.status_code}_{code}")
        return self._parse(body, len(points))

    def _parse(self, body: dict, n_points: int) -> Route:
        """Check the whole shape before use: code=Ok with a wrong body is an engine error
        (502 / status error), never an IndexError (500) or a number outside the contract."""
        try:
            waypoints = body["waypoints"]
            if not isinstance(waypoints, list) or len(waypoints) != n_points:
                raise EngineError("unexpected_osrm_body: waypoints")
            for wp in waypoints:
                if _metric(wp["distance"]) > self.max_snap_m:
                    raise NoRoute("off_graph")
            r = body["routes"][0]
            raw_legs = r["legs"]
            # One leg per pair of neighbouring points: legs[0] is "to the station".
            if not isinstance(raw_legs, list) or len(raw_legs) != n_points - 1:
                raise EngineError("unexpected_osrm_body: legs")
            legs = tuple(Leg(_metric(l["distance"]), _metric(l["duration"])) for l in raw_legs)
            coords = r["geometry"]["coordinates"]
            if not isinstance(coords, list) or not coords or not all(
                    isinstance(c, list) and len(c) == 2 and all(
                        isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                        for v in c) for c in coords):
                raise EngineError("unexpected_osrm_body: geometry")
            return Route(_metric(r["distance"]), _metric(r["duration"]), legs,
                         _two_points([[float(v) for v in c] for c in coords]))
        except (NoRoute, EngineError):
            raise
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
            raise EngineError("unexpected_osrm_body") from exc

    def ping(self) -> bool:
        """OSRM has no /health. A healthy OSRM JSON answer (Ok or NoSegment) means the engine
        has a graph loaded and answers; a refused connection, a timeout or any other
        status or code means down."""
        try:
            resp = httpx.get(f"{self.base}/nearest/v1/{self.profile}/0,0",
                             timeout=self.ping_timeout_s)
            body = resp.json()
        except (httpx.HTTPError, ValueError):
            return False
        code = _engine_code(body)
        # Only the two healthy answers count: 200 Ok, or 400 NoSegment (graph loaded, the
        # probe point is just far from roads). HTTP 500 {"code": "InternalError"} is down.
        return (resp.status_code, code) in self.PING_OK

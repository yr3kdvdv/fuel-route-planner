"""Geometry of the trip service (B6, #7). Pure: no network, no database.

* Encoded polyline (Google algorithm, precision 5): PlanReady.v1 carries the new route as
  `result.route.geometry_polyline`, points (lat, lon).
* Projection of a GPS point on the route of the current route_version: `along_m` (metres
  driven along the route up to the foot of the perpendicular) and `cross_track_m` (metres from
  the line).

Lengths are measured on the WGS 84 ellipsoid with local radii of curvature at the middle of
each segment (meridional M and prime vertical N): the catalog measures `offset_along_route_m`
on the spheroid (PostGIS geography), so the trip compares like with like. A sphere of mean
radius would be ~0.06 % short on a north-south route: ~100 m at 170 km, a fifth of the 500 m
miss threshold. For segments up to tens of kilometres the local plane differs from the
geodesic by centimetres.
"""
from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass

A = 6_378_137.0                    # WGS 84 semi-major axis, m
F = 1 / 298.257223563
E2 = F * (2 - F)


def radii(lat_deg: float) -> tuple[float, float]:
    """(M, N): meridional and prime-vertical radii of curvature at lat, metres."""
    s = math.sin(math.radians(lat_deg))
    w = 1 - E2 * s * s
    return A * (1 - E2) / w ** 1.5, A / math.sqrt(w)


def _xy(lat0: float, lon0: float, lat: float, lon: float, latm: float) -> tuple[float, float]:
    m, n = radii(latm)
    return (math.radians(lon - lon0) * n * math.cos(math.radians(latm)),
            math.radians(lat - lat0) * m)


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Metres between (lat, lon) points; local ellipsoidal plane, for GPS steps and stops."""
    x, y = _xy(a[0], a[1], b[0], b[1], (a[0] + b[0]) / 2)
    return math.hypot(x, y)


@dataclass(frozen=True)
class Projection:
    along_m: float
    cross_track_m: float


class Line:
    """Route geometry: coordinates [[lon, lat], …] as in GeoJSON (InternalPlan.route.geometry)."""

    def __init__(self, coords: list[list[float]]):
        if len(coords) < 2:
            raise ValueError("a route needs at least two points")
        self.pts = [(float(c[1]), float(c[0])) for c in coords]  # (lat, lon)
        self.cum = [0.0]
        for a, b in zip(self.pts, self.pts[1:]):
            self.cum.append(self.cum[-1] + distance_m(a, b))

    @property
    def length_m(self) -> float:
        return self.cum[-1]

    def project(self, lat: float, lon: float, hint_m: float | None = None) -> Projection:
        """Nearest point of the line. If the route passes the same place twice (cross within
        1 m of the best), the foot closest to `hint_m` (the previous along_m) wins."""
        found: list[tuple[float, float]] = []
        for i, (a, b) in enumerate(zip(self.pts, self.pts[1:])):
            latm = (a[0] + b[0]) / 2
            bx, by = _xy(a[0], a[1], b[0], b[1], latm)
            px, py = _xy(a[0], a[1], lat, lon, latm)
            seg2 = bx * bx + by * by
            t = 0.0 if seg2 == 0 else max(0.0, min(1.0, (px * bx + py * by) / seg2))
            cross = math.hypot(px - t * bx, py - t * by)
            found.append((cross, self.cum[i] + t * (self.cum[i + 1] - self.cum[i])))
        best = min(c for c, _ in found)
        near = [(c, a) for c, a in found if c <= best + 1.0]
        if hint_m is None:
            cross, along = min(near, key=lambda ca: (ca[0], ca[1]))
        else:
            cross, along = min(near, key=lambda ca: (abs(ca[1] - hint_m), ca[0]))
        return Projection(along, cross)

    def point_at(self, along_m: float) -> tuple[float, float]:
        """(lat, lon) at along_m from the start (tests and demo points)."""
        along_m = max(0.0, min(self.length_m, along_m))
        i = max(1, bisect_left(self.cum, along_m))
        a, b = self.pts[i - 1], self.pts[i]
        seg = self.cum[i] - self.cum[i - 1]
        t = 0.0 if seg == 0 else (along_m - self.cum[i - 1]) / seg
        return (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1]))


# --- encoded polyline, precision 5 -------------------------------------------------------------

def decode_polyline(text: str, precision: int = 5) -> list[list[float]]:
    """→ [[lon, lat], …] (GeoJSON order). Raises ValueError on a broken string."""
    coords, index, lat, lon, factor = [], 0, 0, 0, 10 ** precision
    while index < len(text):
        deltas = []
        for _ in range(2):
            shift = result = 0
            while True:
                if index >= len(text):
                    raise ValueError("truncated polyline")
                b = ord(text[index]) - 63
                index += 1
                if b < 0 or b > 63:
                    raise ValueError("invalid polyline character")
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            deltas.append(~(result >> 1) if result & 1 else result >> 1)
        lat += deltas[0]
        lon += deltas[1]
        coords.append([lon / factor, lat / factor])
    return coords


def encode_polyline(coords: list[list[float]], precision: int = 5) -> str:
    """[[lon, lat], …] → encoded polyline of (lat, lon) points."""
    factor, out, prev = 10 ** precision, [], (0, 0)
    for lon, lat in coords:
        cur = (int(round(lat * factor)), int(round(lon * factor)))
        for d in (cur[0] - prev[0], cur[1] - prev[1]):
            v = ~(d << 1) if d < 0 else d << 1
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1F)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        prev = cur
    return "".join(out)

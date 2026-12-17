"""Encoded polyline (Google algorithm, precision 5) for PlanReady.v1 result.route (B6, #7).
Input is GeoJSON order [[lon, lat], …]; the string encodes (lat, lon) points."""
from __future__ import annotations


def encode_polyline(coords, precision: int = 5) -> str:
    factor, out, prev = 10 ** precision, [], (0, 0)
    for lon, lat in coords:
        cur = (int(round(float(lat) * factor)), int(round(float(lon) * factor)))
        for d in (cur[0] - prev[0], cur[1] - prev[1]):
            v = ~(d << 1) if d < 0 else d << 1
            while v >= 0x20:
                out.append(chr((0x20 | (v & 0x1F)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        prev = cur
    return "".join(out)

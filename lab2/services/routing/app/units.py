"""Units of the routing service (contracts/README.md, section 2).

The API carries metres (`_m`) and seconds (`_s`) exactly as the engine gave them. Minutes
and kilometres exist only for people (logs, docs, the planner's `display`) and are never
used for decisions:

    kilometres = metres / 1000          130000 m  -> 130 km
    minutes    = seconds / 60           11580 s   -> 193 min, 780 s -> 13 min
    detour_s   = duration_via_station_s - base.duration_s   (11580 - 10800 = 780 s)

OSRM returns numbers with one decimal (11580.3). In binary floating point
11580.3 - 10800.1 = 780.1999999999989, so the difference is taken on the decimal values of
the same JSON numbers: Decimal("11580.3") - Decimal("10800.1") = 780.2. The planner then
compares detour_s <= max_detour_min * 60 on these unrounded seconds (B5).
"""
from __future__ import annotations

from decimal import Decimal


def difference_s(via_s: float, base_s: float) -> float:
    """via - base on the shortest decimal form of both floats (what JSON carried)."""
    return float(Decimal(repr(float(via_s))) - Decimal(repr(float(base_s))))


def minutes(seconds: float) -> float:
    return seconds / 60


def kilometres(metres: float) -> float:
    return metres / 1000

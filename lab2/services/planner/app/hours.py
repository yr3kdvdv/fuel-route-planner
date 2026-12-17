"""Opening hours at the moment of arrival, in the station's local time (B5, #6).

OSM `opening_hours` is a rich language. The planner understands a strict, common subset and
answers "unknown" for everything else, because a wrong "closed" would hide a station and a
wrong "open" would send the driver to a closed one:

    24/7
    Mo-Fr 07:00-20:00; Sa 08:00-14:00; Su off
    Mo-Su 06:00-22:00
    Mo,We,Fr 08:00-12:00,14:00-18:00
    22:00-06:00                      (no days = every day; end <= start runs past midnight)

Rules are applied left to right; a later rule replaces the hours of the days it names (OSM
semantics). The end of a range is exclusive: "06:00-22:00" is closed at 22:00:00. A range
that runs past midnight belongs to the day it starts on. Public holidays (PH), months,
weeks, sunrise, comments, "+" (open end), "||" and anything unknown → "unknown".

The time zone is the station's IANA zone, not the driver's: a station in Europe/Budapest
(UTC+1 in winter) that opens at 10:00 is still closed when the driver arrives at 10:30
Bucharest time (09:30 in Budapest).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAYS = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
_DAY_RANGE = re.compile(r"^(Mo|Tu|We|Th|Fr|Sa|Su)(?:-(Mo|Tu|We|Th|Fr|Sa|Su))?$")
_TIME_RANGE = re.compile(r"^([01]\d|2[0-4]):([0-5]\d)-([01]\d|2[0-4]):([0-5]\d)$")
DAY_S = 24 * 3600


@dataclass(frozen=True)
class Hours:
    status: str              # "open" | "closed" | "unknown"
    closes_at: str | None    # "22:00" when open and the closing time today is known
    always_open: bool = False


class Unparsed(ValueError):
    pass


def _days(token: str) -> list[int]:
    out: list[int] = []
    for part in token.split(","):
        m = _DAY_RANGE.match(part)
        if not m:
            raise Unparsed(part)
        a = DAYS.index(m.group(1))
        b = DAYS.index(m.group(2)) if m.group(2) else a
        i = a
        while True:  # Fr-Mo wraps over the week end
            out.append(i)
            if i == b:
                break
            i = (i + 1) % 7
    return out


def _ranges(token: str) -> list[tuple[int, int]]:
    out = []
    for part in token.split(","):
        m = _TIME_RANGE.match(part)
        if not m:
            raise Unparsed(part)
        h1, m1, h2, m2 = map(int, m.groups())
        start, end = h1 * 3600 + m1 * 60, h2 * 3600 + m2 * 60
        if start >= DAY_S or end > DAY_S:  # 24:30 and a start at 24:00 are not times
            raise Unparsed(part)
        if end <= start:
            end += DAY_S  # past midnight: 22:00-06:00, and 00:00-00:00 means all day
        out.append((start, end))
    return out


def parse(text: str) -> dict[int, list[tuple[int, int]]] | None:
    """{weekday: [(start_s, end_s), ...]} with end_s up to 48 h, or None when not understood."""
    if not isinstance(text, str) or not text.strip():
        return None
    week: dict[int, list[tuple[int, int]]] = {d: [] for d in range(7)}
    try:
        for rule in text.split(";"):
            tokens = rule.split()
            if not tokens:
                continue  # a trailing ";" is common and harmless
            if tokens == ["24/7"]:
                week = {d: [(0, DAY_S)] for d in range(7)}
                continue
            if _DAY_RANGE.match(tokens[0].split(",")[0]):
                days, rest = _days(tokens[0]), tokens[1:]
            else:
                days, rest = list(range(7)), tokens
            if len(rest) != 1:
                raise Unparsed(rule)
            ranges = [] if rest[0] in ("off", "closed") else _ranges(rest[0])
            for d in days:
                week[d] = ranges
    except Unparsed:
        return None
    return week


def _fmt(seconds: int) -> str:
    seconds %= DAY_S
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}"


def at_arrival(opening_hours: str | None, arrival_utc: datetime, timezone: str) -> Hours:
    """Hours status at the exact (unrounded) arrival time in the station's zone."""
    week = parse(opening_hours) if opening_hours is not None else None
    if week is None:
        return Hours("unknown", None)
    try:
        local = arrival_utc.astimezone(ZoneInfo(timezone))
    except (ZoneInfoNotFoundError, ValueError):
        return Hours("unknown", None)
    always = all(week[d] == [(0, DAY_S)] for d in range(7))
    day = local.weekday()
    t = local.hour * 3600 + local.minute * 60 + local.second + local.microsecond / 1e6
    for start, end in week[day]:
        if start <= t < end:
            return Hours("open", None if always else _fmt(end), always)
    for start, end in week[(day - 1) % 7]:  # yesterday's range running past midnight
        if end > DAY_S and t < end - DAY_S:
            return Hours("open", _fmt(end), always)
    return Hours("closed", None)


def next_opening(opening_hours: str | None, arrival_utc: datetime, timezone: str) -> str | None:
    """"10:00" when the station opens later the same local day (for the explanation)."""
    week = parse(opening_hours) if opening_hours is not None else None
    if week is None:
        return None
    local = arrival_utc.astimezone(ZoneInfo(timezone))
    t = local.hour * 3600 + local.minute * 60 + local.second
    later = sorted(start for start, _ in week[local.weekday()] if start > t)
    return _fmt(later[0]) if later else None

"""Station selection and explanations (B5, #6). Pure: no network, no database.

Input numbers are exact Fractions built from the decimal text of JSON numbers (what the
dependencies sent), so every comparison below is unrounded (contracts/README.md, section 3):

    reachable:  distance_m × consumption ≤ (fuel_l − reserve_l) × 100 000
                (same as fuel_at_arrival_l ≥ reserve_l, without a division)
    detour:     detour_s ≤ max_detour_min × 60
    after refuel: (tank_l − reserve_l) × 100 000 ≥ (distance_via − distance_to) × consumption

Rounding exists only in `display` and in the human sentences of `explanation`.

Rules (rest.md, planner): fuel type before routing; then road reachability, detour limit and
opening hours at the local arrival time; "unknown" hours are allowed with a warning and do not
take part in the order. Order: detour_s ↑, distance_to_station_m ↑, station_id ↑ — the same
input always gives the same order.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math
from decimal import Decimal
from fractions import Fraction
from zoneinfo import ZoneInfo

from . import hours

M_PER_100KM = 100_000
FUEL_NAMES = {"petrol": "бензин", "diesel": "дизель", "lpg": "газ (LPG)", "cng": "метан (CNG)",
              "electric": "электричество"}
REASON_TEXT = {
    "no_stations_in_corridor": "В коридоре маршрута нет АЗС.",
    "no_matching_fuel": "В коридоре маршрута нет АЗС с нужным топливом ({fuel}).",
    "all_beyond_range": "Все станции с топливом «{fuel}» дальше запаса хода с учётом резерва {reserve} л.",
    "all_exceed_detour": "Все достижимые станции требуют объезда больше {limit} мин.",
    "all_closed_at_arrival": "Все подходящие станции закрыты к моменту прибытия.",
    "mixed": "Ни одна станция не прошла все проверки: причины у каждой свои (см. excluded).",
}
SUMMARY_NO = {
    "no_stations_in_corridor": "в коридоре маршрута нет АЗС",
    "no_matching_fuel": "нет АЗС с нужным топливом",
    "all_beyond_range": "все станции дальше запаса хода",
    "all_exceed_detour": "все станции требуют слишком большого объезда",
    "all_closed_at_arrival": "все станции закрыты к прибытию",
    "mixed": "ни одна станция не прошла все проверки",
}


def exact(value) -> Fraction:
    """A JSON number (int, Decimal from parse_float, or float) as an exact Fraction of its
    decimal text: 0.1 is 1/10, not the nearest binary double."""
    if isinstance(value, bool):
        raise TypeError("boolean is not a number")
    if isinstance(value, float):
        return Fraction(Decimal(repr(value)))
    return Fraction(value)


def num(value: Fraction) -> int | float:
    """Machine field: the nearest JSON number, no rounding beyond what a double holds."""
    return int(value) if value.denominator == 1 else float(value)


def _decimal_text(units: int, places: int) -> str:
    """units × 10^-places as text, from integers only (no Decimal context, no 28-digit cap)."""
    sign, digits = ("-" if units < 0 else ""), str(abs(units))
    if places == 0:
        return sign + digits
    digits = digits.rjust(places + 1, "0")
    return f"{sign}{digits[:-places]}.{digits[-places:]}"


def half_up(value: Fraction, places: int) -> str:
    """Round half away from zero to `places` decimals. Exact for any size: a consumption of
    1e-30 l/100 km gives a range of 2e35 km, which a 28-digit Decimal quantize refused with
    InvalidOperation → 500 (Codex review of 312faa7, D2)."""
    scaled = Fraction(value) * 10 ** places
    units = math.floor(abs(scaled) + Fraction(1, 2))
    return _decimal_text(-units if scaled < 0 else units, places)


def km_text(metres: Fraction) -> str:
    return f"{half_up(metres / 1000, 1)} км"


def litres_text(litres: Fraction) -> str:
    return f"{half_up(litres, 1)} л"


def minutes_text(seconds: Fraction) -> str:
    return f"{half_up(seconds / 60, 0)}"


def plain(value: Fraction) -> str:
    """5 → "5", 4.994 → "4.994", 4.9999999999999998 → itself: exact decimal text when the
    value has a finite decimal form (litres and metres from JSON always do), else 6 decimals."""
    value = Fraction(value)
    den, places = value.denominator, 0
    for p in (2, 5):
        k = 0
        while den % p == 0:
            den //= p
            k += 1
        places = max(places, k)
    if den != 1:
        places = 6
    text = half_up(value, places)
    return text.rstrip("0").rstrip(".") if "." in text else text


@dataclass
class Vehicle:
    fuel_type: str
    tank_l: Fraction
    consumption: Fraction       # litres per 100 km
    fuel_l: Fraction
    reserve_l: Fraction

    def at(self, distance_m: Fraction) -> Fraction:
        return self.fuel_l - distance_m * self.consumption / M_PER_100KM

    def reaches(self, distance_m: Fraction) -> bool:
        return distance_m * self.consumption <= (self.fuel_l - self.reserve_l) * M_PER_100KM

    @property
    def range_m(self) -> Fraction:
        return max(Fraction(0), self.fuel_l - self.reserve_l) * M_PER_100KM / self.consumption


@dataclass
class Inputs:
    vehicle: Vehicle
    route_distance_m: Fraction
    route_duration_s: Fraction
    departure: datetime                      # aware
    max_detour_min: Fraction
    plan_timezone: str
    stations: list[dict]                     # corridor stations (catalog), numbers exact
    detours: dict[str, dict]                 # station_id -> routing result, numbers exact
    unchecked: dict[str, str] = field(default_factory=dict)  # station_id -> timeout|error|capacity
    capacity: int = 100                      # stations one wave of detours can check
    behind_ids: frozenset[str] = frozenset()


def stations_word(n: int) -> str:
    """1 станция, 2 станции, 5 станций, 21 станция, 11 станций."""
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} станция"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} станции"
    return f"{n} станций"


def unchecked_causes(unchecked: dict[str, str], capacity: int) -> tuple[str, str]:
    """(causes, advice) for stations that were not checked (Codex reviews of 12f9a4e and
    ecb2313, D9). Each cause is named truthfully — the planner's own limit is not routing's
    failure — and there is exactly one piece of advice that fits all causes together:
    a retry helps only the temporary ones, never the stations beyond the limit."""
    counts = {c: list(unchecked.values()).count(c) for c in ("timeout", "error", "capacity")}
    text = {"timeout": "сервис маршрутов не ответил вовремя: {n}",
            "error": "сервис маршрутов ответил ошибкой: {n}",
            "capacity": "превышен лимит расчёта planner — не больше {cap} АЗС с нужным топливом "
                        "за один запрос: {n}"}
    causes = "; ".join(text[c].format(n=n, cap=capacity) for c, n in counts.items() if n)
    temporary, limit = counts["timeout"] + counts["error"], counts["capacity"]
    if temporary and limit:
        advice = ("Повторите запрос, чтобы проверить станции с временной ошибкой. Для проверки "
                  "станций сверх лимита уменьшите коридор или разбейте маршрут.")
    elif limit:
        advice = "Повтор не поможет: уменьшите коридор или разбейте маршрут."
    elif temporary:
        advice = "Повторите запрос позже."
    else:
        advice = ""
    return causes, advice


class NoCandidatesButUnchecked(Exception):
    """Nothing suitable and some stations were not checked: not "no stations" (rest.md).
    `timeout` is True when at least one cause was a timeout (504 has priority), else 502 —
    the contract's only codes for this case, also when the cause is the planner's limit;
    `causes` tells the driver the real reason."""

    def __init__(self, timeout: bool, unchecked: list[str], causes: str, advice: str):
        super().__init__("partial")
        self.timeout, self.unchecked, self.causes, self.advice = timeout, unchecked, causes, advice


def _base(st: dict) -> dict:
    return {"station_id": st["station_id"], "name": st["name"], "brand": st["brand"],
            "location": st["location"], "fuel_types": st["fuel_types"],
            "offset_along_route_m": num(st["offset_along_route_m"]),
            "distance_from_line_m": num(st["distance_from_line_m"])}


def _local(dt: datetime, tz: str) -> datetime:
    try:
        return dt.astimezone(ZoneInfo(tz))
    except Exception:  # noqa: BLE001 - unknown zone: keep the given offset
        return dt


def _hours_text(h: hours.Hours) -> str:
    if h.status == "unknown":
        return "график неизвестен"
    if h.always_open:
        return "круглосуточно"
    return f"открыто до {h.closes_at}" if h.closes_at else "открыто"


def evaluate(inp: Inputs) -> dict:
    """The plan body without plan_id/created_at. Raises NoCandidatesButUnchecked."""
    v, limit_s = inp.vehicle, inp.max_detour_min * 60
    candidates, excluded = [], []
    fuel_name = FUEL_NAMES.get(v.fuel_type, v.fuel_type)
    for st in inp.stations:
        sid = st["station_id"]
        if sid in inp.behind_ids:
            excluded.append({**_base(st), "reasons": ["behind_position"],
                             "explanation": "Станция уже позади текущей позиции."})
            continue
        if v.fuel_type not in st["fuel_types"]:
            have = ", ".join(FUEL_NAMES.get(f, f) for f in st["fuel_types"])
            excluded.append({**_base(st), "reasons": ["fuel_type_mismatch"],
                             "explanation": f"Есть только {have}, а у автомобиля {fuel_name}."})
            continue
        if sid in inp.unchecked:
            continue  # listed in unchecked_station_ids, neither a candidate nor excluded
        d = inp.detours[sid]
        if d["status"] == "no_route":
            # No road to the station at all (routing checked it and found no path). Reachability
            # is decided by road distance (brief), and here it is unbounded: the station is not
            # reachable with any fuel. The contract has no separate reason code for it.
            excluded.append({**_base(st), "reasons": ["below_reserve_at_arrival"],
                             "explanation": "Исключена: недостижима по дорогам — маршрут до станции "
                                            "не найден, хотя по прямой она в коридоре."})
            continue
        to_m, to_s = d["distance_to_station_m"], d["duration_to_station_s"]
        via_m, via_s, detour_s = d["distance_via_station_m"], d["duration_via_station_s"], d["detour_s"]
        arrival = inp.departure + timedelta(seconds=float(to_s))
        arrival_local = _local(arrival, st["timezone"])
        h = hours.at_arrival(st["opening_hours"], arrival, st["timezone"])
        fuel_at = v.at(to_m)
        reasons = []
        if not v.reaches(to_m):
            reasons.append("below_reserve_at_arrival")
        if detour_s > limit_s:
            reasons.append("detour_exceeds_limit")
        if h.status == "closed":
            reasons.append("closed_at_arrival")
        numbers = {"distance_to_station_m": num(to_m), "duration_to_station_s": num(to_s),
                   "arrival_at": arrival_local.isoformat(), "timezone": st["timezone"],
                   "opening_hours": st["opening_hours"], "hours_status": h.status,
                   "fuel_at_arrival_l": num(fuel_at),
                   # the base of the same routing answer: detour_s = via − base exactly
                   "base_duration_s": num(d.get("base_duration_s", inp.route_duration_s)),
                   "duration_via_station_s": num(via_s), "detour_s": num(detour_s),
                   "distance_via_station_m": num(via_m)}
        detour_min, limit_min = minutes_text(detour_s), plain(inp.max_detour_min)
        hhmm = arrival_local.strftime("%H:%M")
        if reasons:
            why = []
            if "below_reserve_at_arrival" in reasons:
                if fuel_at < 0:
                    why.append(f"топлива не хватит даже доехать (расчётный остаток {plain(fuel_at)} л)")
                else:
                    # The decision compares litres exactly; a rounded distance comparison could
                    # read "200000.00 м < 200000 м" (Codex review of f4f49a9, D8). Litres from
                    # decimal inputs always have a finite decimal form, so plain() is exact.
                    left, reserve = plain(fuel_at), plain(v.reserve_l)
                    shown = (f"останется {left} л, это меньше резерва {reserve} л" if left != reserve
                             else f"останется чуть меньше резерва {reserve} л")
                    why.append(f"при прибытии {shown} (точное сравнение до округления); на экране "
                               f"≈{litres_text(fuel_at)} и запас ≈{half_up(v.range_m / 1000, 0)} км")
            if "detour_exceeds_limit" in reasons:
                why.append(f"по прямой {half_up(st['distance_from_line_m'], 0)} м от трассы, но заезд по "
                           f"дорогам добавляет {detour_min} мин ({plain(detour_s)} с) при лимите "
                           f"{limit_min} мин ({plain(limit_s)} с)")
            if "closed_at_arrival" in reasons:
                opens = hours.next_opening(st["opening_hours"], arrival, st["timezone"])
                why.append(f"прибытие в {hhmm} по местному времени станции ({st['timezone']}), "
                           + (f"станция открывается в {opens}" if opens else "станция закрыта"))
            item = {**_base(st), **numbers, "reasons": reasons,
                    "explanation": "Исключена: " + "; ".join(why) + "."}
            if "below_reserve_at_arrival" in reasons:
                item["display"] = {"distance": km_text(to_m),
                                   "fuel_at_arrival": f"≈{litres_text(fuel_at)} (ниже резерва)"}
            excluded.append(item)
            continue
        after_ok = (v.tank_l - v.reserve_l) * M_PER_100KM >= (via_m - to_m) * v.consumption
        warnings = []
        if h.status == "unknown":
            warnings.append("hours_unknown")
        if not after_ok:
            warnings.append("refuel_not_enough_to_destination")
        spare = fuel_at - v.reserve_l
        parts = [f"Достижима: до станции {km_text(to_m)} по дорогам, при прибытии ≈{litres_text(fuel_at)} "
                 f"({'ровно резерв' if spare == 0 else 'запас ' + litres_text(spare) + ' сверх резерва'} "
                 f"{plain(v.reserve_l)} л)",
                 f"объезд {detour_min} мин из {limit_min}"]
        if h.status == "open":
            parts.append("открыта круглосуточно" if h.always_open
                         else f"открыта в {hhmm} по местному времени")
        else:
            parts.append("график неизвестен: в источнике нет разобранных часов работы, уточните перед поездкой")
        parts.append("после полной заправки до финиша хватит" if after_ok
                     else "после полной заправки до финиша не хватит — понадобится ещё остановка")
        candidates.append({**_base(st), **numbers, "after_refuel_reaches_destination": after_ok,
                           "warnings": warnings, "explanation": ", ".join(parts) + ".",
                           "display": {"distance": km_text(to_m),
                                       "fuel_at_arrival": f"≈{litres_text(fuel_at)}",
                                       # OSRM may find the via-station route shorter: −1 мин
                                       "detour": f"{'+' if detour_s >= 0 else '−'}{minutes_text(abs(detour_s))} мин",
                                       "arrival_local": hhmm,
                                       "hours": _hours_text(h)},
                           "_key": (detour_s, to_m, sid)})
    candidates.sort(key=lambda c: c["_key"])
    for rank, c in enumerate(candidates, 1):
        c.pop("_key")
        c["rank"] = rank
    excluded.sort(key=lambda e: (e["offset_along_route_m"], e["station_id"]))

    unchecked = sorted(inp.unchecked)
    causes, advice = unchecked_causes(inp.unchecked, inp.capacity)
    if unchecked and not candidates:
        raise NoCandidatesButUnchecked("timeout" in inp.unchecked.values(), unchecked, causes, advice)

    fuel_dest = v.at(inp.route_distance_m)
    no_stop = v.reaches(inp.route_distance_m)
    reason = None
    if no_stop:
        status = "reachable_without_stop"
        summary = ("Доедете без заправки. АЗС по пути показаны для просмотра." if candidates
                   else "Доедете без заправки. Подходящих АЗС по пути нет, но остановка и не нужна.")
    elif candidates:
        status = "stop_required"
        summary = ("До финиша без заправки не хватит. " +
                   ("Подходит одна АЗС — выберите её." if len(candidates) == 1
                    else f"Выберите одну из {len(candidates)} АЗС."))
    else:
        status = "no_suitable_stations"
        code = reason_code(excluded)
        reason = {"code": code, "message": REASON_TEXT[code].format(
            fuel=fuel_name, reserve=plain(v.reserve_l), limit=plain(inp.max_detour_min))}
        summary = f"Подходящих АЗС нет: {SUMMARY_NO[code]}."
    if unchecked:
        summary += f" Не проверено станций: {len(unchecked)} ({causes}). {advice}"
    return {
        "status": status, "reason": reason,
        "completeness": "partial" if unchecked else "complete",
        "unchecked_station_ids": unchecked, "timezone": inp.plan_timezone,
        "route": {"distance_m": num(inp.route_distance_m), "duration_s": num(inp.route_duration_s)},
        "fuel": {"fuel_l": num(v.fuel_l), "reserve_l": num(v.reserve_l), "range_m": num(v.range_m),
                 "fuel_at_destination_l": num(fuel_dest), "estimate": True},
        "display": {"range": f"≈{half_up(v.range_m / 1000, 0)} км", "summary": summary},
        "candidates": candidates, "excluded": excluded,
    }


def reason_code(excluded: list[dict]) -> str:
    """М9: the reason the driver cannot fix by relaxing another filter (rest.md)."""
    left = [e for e in excluded if "behind_position" not in e["reasons"]]
    if not left:
        return "no_stations_in_corridor"
    matching = [e for e in left if "fuel_type_mismatch" not in e["reasons"]]
    if not matching:
        return "no_matching_fuel"
    for reason, code in (("below_reserve_at_arrival", "all_beyond_range"),
                         ("detour_exceeds_limit", "all_exceed_detour"),
                         ("closed_at_arrival", "all_closed_at_arrival")):
        if all(reason in e["reasons"] for e in matching):
            return code
    return "mixed"

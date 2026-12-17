"""B5 (#6) part 1: the selection rules on fixed numbers, without network (pure functions).

The worked example of the Issue: a 400 km road from Iasi, petrol, 7 l/100 km, reserve 5 l.
50 l reaches 642 857.14 m, 25 l reaches 285 714.29 m. All expectations are computed by hand
in the comments, never by the code under test.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction as F
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve()
sys.path.insert(0, os.environ.get("PLANNER_DIR") or str(_HERE.parents[2] / "services" / "planner"))

from app import hours, planning  # noqa: E402

DEPART = datetime.fromisoformat("2026-12-15T08:00:00+02:00")  # Tuesday


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(timezone.utc)


# --- opening hours at the local arrival time ---------------------------------------------

@pytest.mark.parametrize("text, local, status", [
    ("24/7", "2026-12-15T03:00:00+02:00", "open"),
    ("Mo-Su 10:00-20:00", "2026-12-15T09:54:55.5+02:00", "closed"),   # st-150: 5 s before 10:00
    ("Mo-Su 10:00-20:00", "2026-12-15T10:00:00+02:00", "open"),       # start is inclusive
    ("Mo-Su 06:00-22:00", "2026-12-15T21:59:59.9+02:00", "open"),
    ("Mo-Su 06:00-22:00", "2026-12-15T22:00:00+02:00", "closed"),     # end is exclusive
    ("Mo-Fr 07:00-20:00; Sa 08:00-14:00; Su off", "2026-12-20T12:00:00+02:00", "closed"),  # Sunday
    ("Mo-Fr 07:00-20:00; Sa 08:00-14:00", "2026-12-19T13:59:00+02:00", "open"),            # Saturday
    ("Mo-Su 08:00-20:00; Tu off", "2026-12-15T12:00:00+02:00", "closed"),  # later rule wins
    ("Mo,We,Fr 08:00-12:00,14:00-18:00", "2026-12-16T13:00:00+02:00", "closed"),  # lunch break
    ("Mo,We,Fr 08:00-12:00,14:00-18:00", "2026-12-16T14:30:00+02:00", "open"),
    ("Fr 22:00-06:00", "2026-12-19T05:59:00+02:00", "open"),    # Friday night runs into Saturday
    ("Fr 22:00-06:00", "2026-12-19T06:00:00+02:00", "closed"),
    ("22:00-06:00", "2026-12-15T23:30:00+02:00", "open"),       # no days: every day
    ("Mo-Fr 08:00-18:00; PH off", "2026-12-15T12:00:00+02:00", "unknown"),  # PH is not parsed
    ("sunrise-sunset", "2026-12-15T12:00:00+02:00", "unknown"),
    ("Mo-Su 08:00+", "2026-12-15T12:00:00+02:00", "unknown"),
    ("Mo-Su 25:00-26:00", "2026-12-15T12:00:00+02:00", "unknown"),
    ("", "2026-12-15T12:00:00+02:00", "unknown"),
    (None, "2026-12-15T12:00:00+02:00", "unknown"),
])
def test_hours_status(text, local, status):
    assert hours.at_arrival(text, utc(local), "Europe/Bucharest").status == status


def test_hours_use_station_zone_not_driver_zone():
    # 10:39:25.5 in Bucharest (UTC+2) is 09:39:25.5 in Budapest (UTC+1): st-210 opens at 10:00.
    arrival = utc("2026-12-15T10:39:25.5+02:00")
    assert hours.at_arrival("Mo-Su 10:00-20:00", arrival, "Europe/Bucharest").status == "open"
    assert hours.at_arrival("Mo-Su 10:00-20:00", arrival, "Europe/Budapest").status == "closed"


def test_hours_daylight_saving_offset_of_arrival_day():
    # 2026-03-29 Bucharest switches to UTC+3 at 03:00. 07:30 UTC is 10:30 local (not 09:30).
    arrival = datetime(2026, 3, 29, 7, 30, tzinfo=timezone.utc)
    assert hours.at_arrival("Mo-Su 10:00-20:00", arrival, "Europe/Bucharest").status == "open"


# --- one station through evaluate() -------------------------------------------------------

def station(sid, *, to_m, to_s, detour_s, fuels=("petrol",), opening="24/7",
            tz="Europe/Bucharest", offset=None, spur_m=100):
    st = {"station_id": sid, "name": sid, "brand": "DemoFuel", "location": {"lat": 46.0, "lon": 27.0},
          "fuel_types": list(fuels), "opening_hours": opening, "timezone": tz,
          "offset_along_route_m": F(offset if offset is not None else to_m - spur_m),
          "distance_from_line_m": F(200)}
    detour = {"status": "ok", "distance_to_station_m": F(to_m), "duration_to_station_s": F(to_s),
              "distance_via_station_m": F(400_000 + 2 * spur_m),
              "duration_via_station_s": F(18_000) + F(detour_s), "detour_s": F(detour_s)}
    return st, detour


def plan(stations, *, fuel_l, tank_l=50, limit_min=10, unchecked=None, fuel_type="petrol"):
    v = planning.Vehicle(fuel_type, F(tank_l), F(7), planning.exact(fuel_l), F(5))
    return planning.evaluate(planning.Inputs(
        vehicle=v, route_distance_m=F(400_000), route_duration_s=F(18_000), departure=DEPART,
        max_detour_min=planning.exact(limit_min), plan_timezone="Europe/Bucharest",
        stations=[s for s, _ in stations], detours={s["station_id"]: d for s, d in stations},
        unchecked=unchecked or {}))


def ids(items):
    return [i["station_id"] for i in items]


def test_range_numbers_50_and_25_litres():
    full, half = plan([], fuel_l=50), plan([], fuel_l=25)
    # (50 − 5) / 7 × 100 000 = 642 857.142857… m; 50 − 400 × 0.07 = 22 l at the finish
    assert full["status"] == "reachable_without_stop"
    assert full["fuel"]["range_m"] == pytest.approx(642857.1428571428, abs=1e-9)
    assert full["fuel"]["fuel_at_destination_l"] == 22 and full["display"]["range"] == "≈643 км"
    # (25 − 5) / 7 × 100 000 = 285 714.2857… m < 400 000 m; 25 − 28 = −3 l at the finish
    assert half["fuel"]["range_m"] == pytest.approx(285714.2857142857, abs=1e-9)
    assert half["fuel"]["fuel_at_destination_l"] == -3 and half["display"]["range"] == "≈286 км"
    # no station in the corridor and a stop is needed: an explicit answer, not an error
    assert half["status"] == "no_suitable_stations"
    assert half["reason"]["code"] == "no_stations_in_corridor" and half["completeness"] == "complete"


def test_reserve_boundary_before_rounding():
    # 25 − 285.7 × 0.07 = 5.001 ≥ 5 → candidate; 25 − 285.8 × 0.07 = 4.994 < 5 → excluded,
    # although both show "≈5.0 л" and the range shows "≈286 км".
    a = station("st-a", to_m=285_700, to_s=12_856.5, detour_s=300)
    b = station("st-b", to_m=285_800, to_s=12_861, detour_s=300)
    p = plan([a, b], fuel_l=25)
    assert ids(p["candidates"]) == ["st-a"]
    assert p["candidates"][0]["fuel_at_arrival_l"] == 5.001
    assert p["candidates"][0]["display"]["fuel_at_arrival"] == "≈5.0 л"
    ex = p["excluded"][0]
    assert ex["station_id"] == "st-b" and ex["reasons"] == ["below_reserve_at_arrival"]
    assert ex["fuel_at_arrival_l"] == 4.994 and "4.994" in ex["explanation"]
    assert ex["display"]["fuel_at_arrival"] == "≈5.0 л (ниже резерва)"


def test_exactly_reserve_is_reachable():
    # 19 l: (19 − 5) / 7 × 100 000 = 200 000 m. At 200 000 m exactly 5 l are left: allowed (>=).
    at = station("st-at", to_m=200_000, to_s=9_120, detour_s=240)
    past = station("st-past", to_m=200_001, to_s=9_121, detour_s=240)
    p = plan([at, past], fuel_l=19)
    assert ids(p["candidates"]) == ["st-at"] and p["candidates"][0]["fuel_at_arrival_l"] == 5
    assert "ровно резерв" in p["candidates"][0]["explanation"]
    assert p["excluded"][0]["reasons"] == ["below_reserve_at_arrival"]


@pytest.mark.parametrize("limit, kept", [(10, False), (12.99, False), (13, True), (14, True)])
def test_detour_13_minutes_against_limits(limit, kept):
    # 193 min − 180 min = 780 s. Limit 10 min = 600 s → excluded; 13 min = 780 s → kept (<=).
    s = station("st-120", to_m=120_000, to_s=5_678.75, detour_s=780, spur_m=2_250)
    p = plan([s], fuel_l=25, limit_min=limit)
    assert (ids(p["candidates"]) == ["st-120"]) is kept
    if not kept:
        assert p["excluded"][0]["reasons"] == ["detour_exceeds_limit"]
        assert "13 мин" in p["excluded"][0]["explanation"]


def test_detour_just_over_limit_is_not_rounded_down():
    # 600.4 s would display "+10 мин", but 600.4 > 600: excluded at limit 10.
    s = station("st-x", to_m=120_000, to_s=5_400, detour_s=F("600.4"))
    p = plan([s], fuel_l=25, limit_min=10)
    assert p["candidates"] == [] and p["excluded"][0]["reasons"] == ["detour_exceeds_limit"]


def test_order_detour_then_distance_then_id_and_repeatable():
    s170 = station("st-170", to_m=170_000, to_s=7_765.5, detour_s=240)
    s200b = station("st-200b", to_m=200_000, to_s=9_115.5, detour_s=240)
    s200a = station("st-200a", to_m=200_000, to_s=9_115.5, detour_s=240)
    s150 = station("st-150", to_m=150_000, to_s=6_895.5, detour_s=300, opening="24/7")
    given = [s200b, s150, s200a, s170]
    first = plan(given, fuel_l=25)
    assert ids(first["candidates"]) == ["st-170", "st-200a", "st-200b", "st-150"]
    assert [c["rank"] for c in first["candidates"]] == [1, 2, 3, 4]
    for order in (list(reversed(given)), given[1:] + given[:1]):
        assert ids(plan(order, fuel_l=25)["candidates"]) == ids(first["candidates"])


def test_fuel_closed_unknown():
    diesel = station("st-100", to_m=100_000, to_s=4_615.5, detour_s=240, fuels=("diesel",))
    closed = station("st-150", to_m=150_000, to_s=6_895.5, detour_s=300, opening="Mo-Su 10:00-20:00")
    unknown = station("st-240", to_m=240_000, to_s=10_971, detour_s=360, opening=None)
    budapest = station("st-210", to_m=210_000, to_s=9_565.5, detour_s=240,
                       opening="Mo-Su 10:00-20:00", tz="Europe/Budapest")
    p = plan([diesel, closed, unknown, budapest], fuel_l=25)
    by_id = {e["station_id"]: e for e in p["excluded"]}
    assert by_id["st-100"]["reasons"] == ["fuel_type_mismatch"]
    assert "distance_to_station_m" not in by_id["st-100"]  # excluded before routing
    assert by_id["st-150"]["reasons"] == ["closed_at_arrival"]
    assert by_id["st-150"]["hours_status"] == "closed"
    assert "09:54" in by_id["st-150"]["explanation"] and "10:00" in by_id["st-150"]["explanation"]
    assert by_id["st-210"]["reasons"] == ["closed_at_arrival"]
    assert by_id["st-210"]["arrival_at"] == "2026-12-15T09:39:25.500000+01:00"
    (c,) = p["candidates"]
    assert c["station_id"] == "st-240" and c["hours_status"] == "unknown"
    assert c["warnings"] == ["hours_unknown"] and c["display"]["hours"] == "график неизвестен"
    assert "открыт" not in c["explanation"]  # unknown is never shown as open


def test_after_refuel_reaches_destination():
    # Tank 20 l: (20 − 5) / 7 × 100 000 = 214 285.71 m after a full refuel.
    # From st-170 the rest is 400 200 − 170 000 = 230 200 m > 214 285.71 m → warning.
    s = station("st-170", to_m=170_000, to_s=7_765.5, detour_s=240)
    small = plan([s], fuel_l=20, tank_l=20)["candidates"][0]
    assert small["after_refuel_reaches_destination"] is False
    assert small["warnings"] == ["refuel_not_enough_to_destination"]
    big = plan([s], fuel_l=25, tank_l=50)["candidates"][0]
    assert big["after_refuel_reaches_destination"] is True and big["warnings"] == []


def test_reason_codes():
    diesel = station("st-100", to_m=100_000, to_s=4_615.5, detour_s=240, fuels=("diesel",))
    far = station("st-170", to_m=170_000, to_s=7_765.5, detour_s=240)
    long = station("st-120", to_m=120_000, to_s=5_678.75, detour_s=780)
    closed = station("st-150", to_m=150_000, to_s=6_895.5, detour_s=300, opening="Mo-Su 10:00-20:00")
    assert plan([diesel], fuel_l=25)["reason"]["code"] == "no_matching_fuel"
    # 6 l: range 14 285.71 m, every petrol station is farther (also the long detour one)
    assert plan([diesel, far, long], fuel_l=6)["reason"]["code"] == "all_beyond_range"
    assert plan([long], fuel_l=25)["reason"]["code"] == "all_exceed_detour"
    assert plan([closed], fuel_l=25)["reason"]["code"] == "all_closed_at_arrival"
    assert plan([long, closed], fuel_l=25)["reason"]["code"] == "mixed"


def test_partial_with_and_without_candidates():
    ok = station("st-170", to_m=170_000, to_s=7_765.5, detour_s=240)
    lost = station("st-200a", to_m=200_000, to_s=9_115.5, detour_s=240)
    p = plan([ok, lost], fuel_l=25, unchecked={"st-200a": "timeout"})
    assert p["completeness"] == "partial" and p["unchecked_station_ids"] == ["st-200a"]
    assert ids(p["candidates"]) == ["st-170"] and ids(p["excluded"]) == []
    with pytest.raises(planning.NoCandidatesButUnchecked) as err:
        plan([lost], fuel_l=25, unchecked={"st-200a": "timeout"})
    assert err.value.timeout is True
    with pytest.raises(planning.NoCandidatesButUnchecked) as err:
        plan([lost], fuel_l=25, unchecked={"st-200a": "error"})
    assert err.value.timeout is False


def test_negative_detour_is_shown_with_a_minus():
    # A road engine can find origin → station → finish 50 s shorter than its "fastest" route.
    s = station("st-neg", to_m=150_000, to_s=6_800, detour_s=-50)
    (c,) = plan([s], fuel_l=25)["candidates"]
    assert c["detour_s"] == -50 and c["display"]["detour"] == "−1 мин"


def test_display_of_huge_and_exact_values():
    # D2: 1e-30 l/100 km → range (25 − 5) / 1e-30 × 100 000 m = 2e36 m, shown without a crash
    v = planning.Vehicle("petrol", F(50), planning.exact(Decimal("1E-30")), F(25), F(5))
    assert planning.half_up(v.range_m / 1000, 0) == "2" + "0" * 33
    assert planning.half_up(F("4.9999999999999998"), 1) == "5.0"
    assert planning.half_up(F(-14006, 1000), 1) == "-14.0" and planning.half_up(F(5, 100), 1) == "0.1"
    assert planning.plain(F("4.9999999999999998")) == "4.9999999999999998"
    assert planning.plain(F(5)) == "5" and planning.plain(F(2, 7)) == "0.285714"
    p = planning.evaluate(planning.Inputs(
        vehicle=v, route_distance_m=F(400_000), route_duration_s=F(18_000), departure=DEPART,
        max_detour_min=F(10), plan_timezone="Europe/Bucharest", stations=[], detours={}))
    assert p["status"] == "reachable_without_stop" and p["display"]["range"].startswith("≈2000")


def test_unchecked_causes_are_named_truthfully():
    # D9: the planner's own limit is not routing's fault; a timeout keeps its priority (504)
    ok = station("st-170", to_m=170_000, to_s=7_765.5, detour_s=240)
    far = station("st-330", to_m=330_000, to_s=15_000, detour_s=300)
    p = plan([ok, far], fuel_l=25, unchecked={"st-330": "capacity"})
    assert "лимит расчёта planner" in p["display"]["summary"] and "маршрутов" not in p["display"]["summary"]
    with pytest.raises(planning.NoCandidatesButUnchecked) as err:
        plan([far], fuel_l=25, unchecked={"st-330": "capacity"})
    assert err.value.timeout is False and err.value.advice.startswith("Повтор не поможет")
    with pytest.raises(planning.NoCandidatesButUnchecked) as err:
        plan([ok, far], fuel_l=25, unchecked={"st-170": "timeout", "st-330": "capacity"})
    assert err.value.timeout is True and "не поможет" not in err.value.advice
    assert err.value.advice.startswith("Повторите запрос, чтобы проверить станции с временной ошибкой")
    assert err.value.causes.startswith("сервис маршрутов не ответил вовремя: 1; превышен лимит")
    assert [planning.stations_word(n) for n in (1, 2, 5, 11, 21, 22, 112)] == [
        "1 станция", "2 станции", "5 станций", "11 станций", "21 станция", "22 станции", "112 станций"]

"""Pure GPS rules of trip (B6, #7): the worked example first, then each rule on its own.

The route is the synthetic planner road (lab2/tests/planner/data/make_fixtures.py): 400 km
from Iasi on bearing 200°. Points are placed at a chosen along/cross distance, so the
expected projection is known before the code runs. The selected station st-node-170 stands
at offset 169 900 m (as the catalog reports it for that road).

Worked example (architecture.md, section 6, with the numbers of this road):
    P1  along 169 400, cross 20, acc 12 m, 10:28   → before the exit, counter 0
    P1' acc 85 m, 10:31                            → noise (accuracy), counter unchanged
    P2  along 170 550, cross 30, acc 15 m, 10:33   → +650 ≥ +500, counter 1
    P3  along 171 200, cross 25, acc 10 m, 10:36   → counter 2 → miss of st-node-170,
        behind = stations with offset < 171 200, next watched candidate st-node-2001,
        fuel estimate 25 − 171.2 × 0.07 = 13.016 l
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

import pytest

from app import geo, rules
from app.rules import Point, State, Station

R = 6_371_008.8
ORIGIN = (47.1585, 27.6014)
T0 = datetime.fromisoformat("2026-12-15T10:28:00+02:00")


def dest(start, bearing_deg, distance_m):
    lat1, lon1 = map(math.radians, start)
    b, d = math.radians(bearing_deg), distance_m / R
    lat2 = math.asin(math.sin(lat1) * math.cos(d) + math.cos(lat1) * math.sin(d) * math.cos(b))
    lon2 = lon1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(lat1),
                             math.cos(d) - math.sin(lat1) * math.sin(lat2))
    return math.degrees(lat2), math.degrees(lon2)


# one vertex every 10 km, as a road geometry would have (GeoJSON order [lon, lat])
COORDS = [[dest(ORIGIN, 200, k * 10_000)[1], dest(ORIGIN, 200, k * 10_000)[0]] for k in range(41)]
LINE = geo.Line(COORDS)


def at(along_m: float, cross_m: float = 0.0, side: int = 1):
    lat, lon = LINE.point_at(along_m)
    return dest((lat, lon), 200 + 90 * side, cross_m) if cross_m else (lat, lon)


def station(sid, offset, candidate=True, cross=200):
    return Station(sid, offset, candidate, at(offset, cross, -1))


STATIONS = (station("st-node-100", 99_900, False), station("st-node-120", 117_750, False),
            station("st-node-150", 149_900, False), station("st-node-170", 169_900),
            station("st-node-999", 180_000, False), station("st-node-2001", 199_900),
            station("st-node-2002", 199_901), station("st-node-240", 239_800),
            station("st-node-2858", 285_700, False))


def point(along, cross, acc, minutes):
    lat, lon = at(along, cross)
    return Point(lat, lon, acc, T0 + timedelta(minutes=minutes))


def active():
    return State(status="active", stations=STATIONS, selected_station_id="st-node-170",
                 watch_station_id=None)


def run(st, pts):
    steps = []
    for p in pts:
        s = rules.step(st, p, LINE)
        st = s.state
        steps.append(s)
    return steps


# --- the worked example -------------------------------------------------------------------

def test_worked_example_three_points_and_one_noise():
    p1 = point(169_400, 20, 12, 0)
    p1n = Point(45.6390, 27.2410, 85, T0 + timedelta(minutes=3))
    p2 = point(170_550, 30, 15, 5)
    p3 = point(171_200, 25, 10, 8)
    s1, s1n, s2, s3 = run(active(), [p1, p1n, p2, p3])

    assert (s1.result, s1.state.miss_counter, s1.trigger) == ("accepted", 0, None)
    assert abs(s1.along_m - 169_400) < 1 and abs(s1.cross_track_m - 20) < 0.5
    assert (s1n.result, s1n.noise_reason, s1n.state.miss_counter) == ("noise", "accuracy", 0)
    assert (s2.result, s2.state.miss_counter, s2.trigger) == ("accepted", 1, None)
    assert s3.trigger == "miss" and s3.missed_station_id == "st-node-170"
    assert s3.behind_station_ids == ("st-node-100", "st-node-120", "st-node-150", "st-node-170")
    assert s3.next_watch_station_id == "st-node-2001"
    assert s3.state.selected_station_id is None and s3.state.watch_station_id == "st-node-2001"
    fuel = rules.fuel_estimate(25, 0, s3.along_m, 7)
    assert abs(fuel - 13.016) < 0.0001  # 25 − 171.2 × 0.07, along within a metre


# --- threshold, noise, off-route ----------------------------------------------------------

def test_miss_threshold_is_inclusive_and_needs_two_points_in_a_row():
    # 169 900 + 499 is not yet past, + 501 is; a point back under the threshold resets
    steps = run(active(), [point(170_399, 10, 5, 0), point(170_401, 10, 5, 1),
                           point(170_350, 10, 5, 2), point(170_600, 10, 5, 3),
                           point(170_700, 10, 5, 4)])
    assert [s.state.miss_counter for s in steps[:4]] == [0, 1, 0, 1]
    assert steps[4].trigger == "miss"


def test_one_wrong_projection_does_not_start_a_recalculation():
    # 170 600 is past the threshold, 170 350 (250 m back: not noise) is not → counter reset
    steps = run(active(), [point(169_000, 10, 5, 0), point(170_600, 10, 5, 2),
                           point(170_350, 10, 5, 3), point(170_700, 10, 5, 4)])
    assert [s.result for s in steps] == ["accepted"] * 4
    assert [s.state.miss_counter for s in steps] == [0, 1, 0, 1]
    assert [s.trigger for s in steps] == [None, None, None, None]


@pytest.mark.parametrize("label, pts, reason", [
    ("accuracy 50.1 m", [point(169_000, 0, 50.1, 1)], "accuracy"),
    ("same recorded_at", [point(169_000, 0, 5, 0), point(169_100, 0, 5, 0)], "order"),
    ("earlier recorded_at", [point(169_000, 0, 5, 2), point(169_100, 0, 5, 1)], "order"),
    ("jump 10 km in 2 min = 300 km/h", [point(160_000, 0, 5, 0), point(170_000, 0, 5, 2)], "speed"),
    ("projection 400 m back", [point(169_000, 0, 5, 0), point(168_600, 0, 5, 1)], "backtrack"),
])
def test_noise_rules(label, pts, reason):
    steps = run(active(), pts)
    assert steps[-1].result == "noise" and steps[-1].noise_reason == reason, label


def test_accuracy_exactly_50_is_accepted_and_backtrack_300_is_accepted():
    steps = run(active(), [point(169_000, 0, 50, 0), point(168_701, 0, 5, 1)])
    assert [s.result for s in steps] == ["accepted", "accepted"]


def test_noise_does_not_break_the_two_point_sequence():
    steps = run(active(), [point(170_600, 10, 5, 0), point(170_700, 10, 85, 1),
                           point(170_800, 10, 5, 2)])
    assert [s.result for s in steps] == ["accepted", "noise", "accepted"]
    assert steps[-1].trigger == "miss"


def test_off_route_two_points_beyond_150_m_and_no_miss():
    # past the station AND 400 m away from the road: a deviation, not a miss
    steps = run(active(), [point(170_600, 400, 5, 0), point(170_800, 420, 5, 1)])
    assert [s.trigger for s in steps] == [None, "off_route"]
    assert steps[-1].state.miss_counter == 0


def test_one_point_off_the_road_resets_nothing_but_does_not_count():
    steps = run(active(), [point(170_600, 10, 5, 0), point(170_700, 200, 5, 1),
                           point(170_800, 10, 5, 2)])
    # 200 m: not ≤ 100 for the miss → counter back to 0; only one off point → not off_route
    assert [s.state.miss_counter for s in steps] == [1, 0, 1]
    assert [s.trigger for s in steps] == [None, None, None]


def test_cross_between_100_and_150_neither_miss_nor_off_route():
    steps = run(active(), [point(170_600, 120, 5, 0), point(170_800, 130, 5, 1)])
    assert [s.trigger for s in steps] == [None, None]


def test_visit_at_the_station_cancels_the_miss():
    st = active()
    sta = next(s for s in STATIONS if s.station_id == "st-node-170")
    lat, lon = sta.location
    near = Point(*dest((lat, lon), 20, 100), 5, T0)          # 100 m from the pump
    still = Point(*dest((lat, lon), 20, 101), 5, T0 + timedelta(minutes=5))  # 1 m in 5 min
    steps = run(st, [near, still, point(170_600, 10, 5, 20), point(170_800, 10, 5, 21)])
    assert steps[0].cross_track_m > 150 and steps[1].cross_track_m > 150  # on the spur
    assert steps[1].state.visited_station_id == "st-node-170"
    assert [s.trigger for s in steps] == [None, None, None, None]  # neither off_route nor miss


def test_far_from_the_station_off_road_is_still_off_route():
    st = active()
    sta = next(s for s in STATIONS if s.station_id == "st-node-170")
    far = [Point(*dest(sta.location, 110, d), 5, T0 + timedelta(minutes=m))
           for d, m in ((300, 0), (400, 1))]  # 300–400 m beyond the station, away from the road
    assert [s.trigger for s in run(st, far)] == [None, "off_route"]


def test_watch_station_in_awaiting_selection():
    st = State(status="awaiting_selection", stations=STATIONS, selected_station_id=None,
               watch_station_id="st-node-170")
    steps = run(st, [point(170_500, 10, 5, 0), point(170_600, 10, 5, 1)])
    assert steps[-1].trigger == "miss" and steps[-1].missed_station_id == "st-node-170"
    assert steps[-1].next_watch_station_id == "st-node-2001"


def test_active_without_selection_has_no_miss_but_has_off_route():
    st = State(status="active", stations=STATIONS, selected_station_id=None, watch_station_id=None)
    steps = run(st, [point(170_600, 10, 5, 0), point(170_800, 10, 5, 1),
                     point(171_000, 300, 5, 2), point(171_200, 300, 5, 3)])
    assert [s.trigger for s in steps] == [None, None, None, "off_route"]


def test_next_watch_skips_stations_behind_and_takes_lowest_offset():
    gone = rules.behind(STATIONS, 200_000)
    assert "st-node-2001" in gone and "st-node-2002" in gone and "st-node-240" not in gone
    assert rules.next_watch(STATIONS, 200_000, set(gone)) == "st-node-240"
    assert rules.next_watch(STATIONS, 290_000, set()) is None


def test_fuel_estimate_manual_base_and_floor():
    assert rules.fuel_estimate(14.0, 171_200, 201_200, 7) == pytest.approx(11.9)
    assert rules.fuel_estimate(1.0, 0, 100_000, 7) == 0.0


# --- geometry -----------------------------------------------------------------------------

def test_polyline_round_trip_and_known_value():
    # the example from the polyline algorithm description
    assert geo.encode_polyline([[-120.2, 38.5], [-120.95, 40.7], [-126.453, 43.252]]) == \
        "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
    back = geo.decode_polyline("_p~iF~ps|U_ulLnnqC_mqNvxq`@")
    assert back == [[-120.2, 38.5], [-120.95, 40.7], [-126.453, 43.252]]
    with pytest.raises(ValueError):
        geo.decode_polyline("_p~iF~ps|U_")


def test_line_length_is_ellipsoidal():
    # 400 km on the sphere of mean radius; the WGS 84 meridian arc there is ~0.06 % shorter
    assert 399_700 < LINE.length_m < 400_000


def test_projection_prefers_the_foot_nearest_to_the_previous_along():
    there_and_back = geo.Line([[27.0, 45.0], [27.0, 45.1], [27.0, 45.0]])
    mid = there_and_back.length_m / 2
    lat = 45.05
    assert there_and_back.project(lat, 27.0, hint_m=mid * 0.5).along_m == pytest.approx(mid / 2, abs=1)
    assert there_and_back.project(lat, 27.0, hint_m=mid * 1.5).along_m == pytest.approx(mid * 1.5, abs=1)

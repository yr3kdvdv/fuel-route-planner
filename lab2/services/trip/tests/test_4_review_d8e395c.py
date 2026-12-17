"""Counterexamples of the Codex review of d8e395c (B6, #7), on the live trip process, API vs trip_db.

D1  a manual correction while PlanReady is pending (6 l after a snapshot of 13.x l) was lost when
    the answer arrived, and the list kept stations computed for 13 l (28.5 km with 14.3 km of range)
D2  driving on while PlanReady is pending: the estimate fell back to the snapshot litres
D3  after off_route the OLD plan_id was accepted: 200 active v2, fuel back to 25 l
D4  a repeated seq answered 200 duplicate with counter 0 instead of the earlier result (202, 2)
"""
from __future__ import annotations

from conftest import on_line, plan_ready, schema_errors, wait_for
from test_3_queue import applications, get, inbox, missed_trip, until_inbox

CONS = 7 / 100_000  # litres per metre


def point(seq, along, hhmm, cross=10, **extra):
    lat, lon = on_line(along, cross)
    return {"seq": seq, "lat": lat, "lon": lon, "accuracy_m": 5,
            "recorded_at": f"2026-12-15T{hhmm}:00+02:00", **extra}


def trip_row(stand, tid):
    return stand.sql("SELECT status, route_version, fuel_base_l, fuel_base_along_m, fuel_source FROM trips"
                     " WHERE trip_id = %s", (tid,))[0]


def test_d1_manual_fuel_while_waiting_is_kept_and_recommendations_follow_it(stand):
    tid, sm2 = missed_trip(stand)                       # snapshot v2 at 170 800 m, 13.044 l
    r = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                           body=point(3, 171_300, "10:32", fuel_l_manual=6))
    assert r.status == 202 and r.json["route_version"] == 3, r.json   # a new recalculation for 6 l
    assert r.json["fuel_estimate_l"] == 6 and r.json["display"]["fuel_estimate"] == "≈6.0 л (введено вручную)"
    sm3 = stand.bus.stop_missed()
    assert schema_errors("StopMissed.v1", sm3) == []
    assert (sm3["route_version"], sm3["fuel"], sm3["missed_station_id"]) == \
        (3, {"fuel_l": 6, "source": "manual"}, sm2["missed_station_id"])
    stand.bus.publish(plan_ready(sm2))                  # the answer computed for 13 l arrives
    assert until_inbox(stand, tid, 1)
    t = get(stand, tid)
    assert (t["status"], t["route_version"], t["fuel_estimate_l"]) == ("replanning", 3, 6)
    assert applications(stand, tid) == [] and inbox(stand, tid) == [(2, "stale_plan_ready")]
    stand.bus.publish(plan_ready(sm3, plan_status="no_suitable_stations"))  # 6 l: nothing in range
    assert until_inbox(stand, tid, 2)
    t = get(stand, tid)
    assert (t["status"], t["route_version"], t["fuel_estimate_l"]) == ("no_suitable_stations", 3, 6)
    assert t["display"]["fuel_estimate"] == "≈6.0 л (введено вручную)" and t["candidates"] == []
    status, version, base, _, source = trip_row(stand, tid)
    manual = stand.sql("SELECT fuel_l_manual FROM positions WHERE trip_id = %s AND seq = 3", (tid,))[0][0]
    assert (status, version, base, source, manual) == ("no_suitable_stations", 3, 6, "manual", 6)


def test_d2_driving_on_while_waiting_keeps_burning_fuel(stand):
    tid, sm2 = missed_trip(stand)
    snap_fuel, snap_along = sm2["fuel"]["fuel_l"], sm2["position"]["along_m"]
    r = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                           body=point(3, snap_along + 1500, "10:32"))
    expected = snap_fuel - 1500 * CONS
    assert r.status == 200 and abs(r.json["fuel_estimate_l"] - expected) < 0.002
    stand.bus.publish(plan_ready(sm2))
    assert until_inbox(stand, tid, 1)
    t = get(stand, tid)
    assert (t["status"], t["route_version"]) == ("awaiting_selection", 2)
    assert abs(t["fuel_estimate_l"] - expected) < 0.002, (t["fuel_estimate_l"], expected)
    assert t["display"]["fuel_estimate"].endswith("(оценка)")
    assert abs(t["last_position"]["along_m"] - 1500) < 15  # reprojected onto the new route
    _, _, base, base_along, source = trip_row(stand, tid)
    # the base moved to the new route as it is now (review 5865e25): the litres at the last
    # point, placed there; minus the metres since it, it is exactly what GET shows
    assert source == "estimated" and abs(base_along - t["last_position"]["along_m"]) < 1e-6
    assert abs(base - (t["last_position"]["along_m"] - base_along) * CONS - t["fuel_estimate_l"]) < 1e-6


def test_d3_off_route_needs_a_new_plan_from_the_current_position(stand):
    stand.bus.purge()
    old_plan = stand.new_plan()
    t = stand.trip.request("POST", "/v1/trips", tok=stand.a,
                           body={"plan_id": old_plan, "selected_station_id": "st-node-170"}).json
    tid = t["trip_id"]
    for seq, along, hhmm in ((1, 50_000, "08:35"), (2, 50_500, "08:36")):
        r = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                               body=point(seq, along, hhmm, cross=420))
    assert r.json["status"] == "off_route"
    fuel_before = r.json["fuel_estimate_l"]
    same = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                              body={"station_id": "st-node-170", "expected_route_version": 1, "plan_id": old_plan})
    other_old = stand.new_plan()  # a plan from the original start, not from where the driver is
    elsewhere = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                                   body={"station_id": "st-node-170", "expected_route_version": 1,
                                         "plan_id": other_old})
    assert (same.status, same.code) == (422, "validation_failed"), same.json
    assert (elsewhere.status, elsewhere.code) == (422, "validation_failed"), elsewhere.json
    after = get(stand, tid)
    assert (after["status"], after["route_version"], after["plan_id"], after["fuel_estimate_l"]) == \
        ("off_route", 1, old_plan, fuel_before)
    here = (r.json["last_position"]["lat"], r.json["last_position"]["lon"])
    fresh = stand.new_plan(origin=here, start_offset=50_500, fuel_l=21.5)
    ok = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                            body={"station_id": "st-node-170", "expected_route_version": 1, "plan_id": fresh})
    assert (ok.status, ok.json["status"], ok.json["route_version"], ok.json["plan_id"]) == (200, "active", 2, fresh)
    # the base is the trip's own estimate; the plan (21.5 l) only has to match it within 0.1 l (review D8)
    assert ok.json["fuel_estimate_l"] == fuel_before and ok.json["last_position"]["along_m"] < 5


def test_d4_repeated_seq_returns_the_earlier_result(stand):
    tid, sm2 = missed_trip(stand)               # seq 2 started the recalculation: 202, counter 2
    first = stand.sql("SELECT count(*) FROM outbox WHERE trip_id = %s", (tid,))[0][0]
    lat, lon = on_line(170_800, 10)
    again = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                               body={"seq": 2, "lat": lat, "lon": lon, "accuracy_m": 5,
                                     "recorded_at": "2026-12-15T10:31:00+02:00"})
    assert again.status == 202, again.json
    assert (again.json["position_result"], again.json["miss_counter"], again.json["route_version"]) == \
        ("duplicate", 2, 2)
    assert again.json["pending"]["event_id"] == sm2["event_id"]
    assert stand.sql("SELECT count(*) FROM outbox WHERE trip_id = %s", (tid,))[0][0] == first == 1
    noise = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                               body=point(3, 171_000, "10:32") | {"accuracy_m": 90})
    rep = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                             body=point(3, 171_000, "10:32") | {"accuracy_m": 90})
    assert (noise.status, noise.json["position_result"]) == (200, "noise")
    assert (rep.status, rep.json["position_result"], rep.json["miss_counter"]) == (200, "duplicate", 0)
    assert wait_for(lambda: True)

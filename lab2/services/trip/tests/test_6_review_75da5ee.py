"""Counterexamples of the Codex review of 75da5ee (B6, #7): GPS chronology x manual fuel x a new plan.
Live trip process, API compared with trip_db.

D8  off_route, a new plan from here for 21.46 l, then the driver types 6 l, then confirms the
    plan computed for 21.46 l: 200 active v2, the 6 l were lost
D9  points out of order: seq 1 (08:35, 20 l), seq 3 (08:37, 6 l), then the late seq 2
    (08:36, 19 l) — classified noise/order, yet it created v3 with 19 l
"""
from __future__ import annotations

from conftest import on_line, plan_ready
from test_3_queue import get, until_inbox


def point(seq, along, hhmm, cross=10, **extra):
    lat, lon = on_line(along, cross)
    return {"seq": seq, "lat": lat, "lon": lon, "accuracy_m": 5,
            "recorded_at": f"2026-12-15T{hhmm}:00+02:00", **extra}


def row(stand, tid):
    return stand.sql("SELECT status, route_version, fuel_base_l, fuel_source, plan_id::text FROM trips"
                     " WHERE trip_id = %s", (tid,))[0]


def test_d8_a_plan_computed_before_a_manual_correction_is_refused(stand):
    stand.bus.purge()
    t = stand.trip.request("POST", "/v1/trips", tok=stand.a,
                           body={"plan_id": stand.new_plan(), "selected_station_id": "st-node-170"}).json
    tid, url = t["trip_id"], f"/v1/trips/{t['trip_id']}/positions"
    stand.trip.request("POST", url, tok=stand.a, body=point(1, 50_000, "08:35", cross=420))
    r = stand.trip.request("POST", url, tok=stand.a, body=point(2, 50_500, "08:36", cross=420))
    est = r.json["fuel_estimate_l"]
    assert r.json["status"] == "off_route" and abs(est - 21.4645) < 0.001
    here = (r.json["last_position"]["lat"], r.json["last_position"]["lon"])
    stale = stand.new_plan(origin=here, start_offset=50_500, fuel_l=est)   # asked before the correction
    m = stand.trip.request("POST", url, tok=stand.a, body=point(3, 50_500, "08:37", cross=420, fuel_l_manual=6))
    assert (m.status, m.json["position_result"], m.json["fuel_estimate_l"]) == (200, "accepted", 6)
    put = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                             body={"station_id": "st-node-170", "expected_route_version": 1, "plan_id": stale})
    assert (put.status, put.code) == (422, "validation_failed"), put.json
    assert put.json["errors"] == [{"field": "plan_id", "code": "plan_fuel_outdated"}]
    assert row(stand, tid)[:4] == ("off_route", 1, 6.0, "manual")
    assert get(stand, tid)["fuel_estimate_l"] == 6
    # a plan for the right 6 l, but its station is out of range: refused as well
    for6 = stand.new_plan(origin=here, start_offset=50_500, fuel_l=6)
    put = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                             body={"station_id": "st-node-170", "expected_route_version": 1, "plan_id": for6})
    assert (put.status, put.json["errors"]) == (422, [{"field": "station_id", "code": "beyond_range"}]), put.json
    # the driver refuels: 25 l, a plan for 25 l from here is accepted and keeps the manual value
    stand.trip.request("POST", url, tok=stand.a, body=point(4, 50_500, "08:45", cross=420, fuel_l_manual=25))
    fresh = stand.new_plan(origin=here, start_offset=50_500, fuel_l=25)
    ok = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                            body={"station_id": "st-node-170", "expected_route_version": 1, "plan_id": fresh})
    assert (ok.status, ok.json["status"], ok.json["route_version"], ok.json["fuel_estimate_l"]) == \
        (200, "active", 2, 25), ok.json
    assert row(stand, tid) == ("active", 2, 25.0, "manual", fresh)


def test_d9_a_late_point_does_not_override_a_newer_manual_correction(stand):
    stand.bus.purge()
    t = stand.trip.request("POST", "/v1/trips", tok=stand.a,
                           body={"plan_id": stand.new_plan(), "selected_station_id": "st-node-170"}).json
    tid, url = t["trip_id"], f"/v1/trips/{t['trip_id']}/positions"
    a = stand.trip.request("POST", url, tok=stand.a, body=point(1, 50_000, "08:35", fuel_l_manual=20))
    assert (a.status, a.json["status"], a.json["fuel_estimate_l"]) == (200, "active", 20)  # 170 km still reachable
    b = stand.trip.request("POST", url, tok=stand.a, body=point(3, 51_000, "08:37", fuel_l_manual=6))
    assert (b.status, b.json["status"], b.json["route_version"]) == (202, "replanning", 2)
    sm = stand.bus.stop_missed()
    assert sm["fuel"] == {"fuel_l": 6, "source": "manual"}
    stand.bus.publish(plan_ready(sm, plan_status="no_suitable_stations"))
    assert until_inbox(stand, tid, 1)
    before = (get(stand, tid), row(stand, tid),
              stand.sql("SELECT count(*) FROM outbox WHERE trip_id = %s", (tid,))[0][0])
    assert before[0]["status"] == "no_suitable_stations" and before[0]["fuel_estimate_l"] == 6
    late = stand.trip.request("POST", url, tok=stand.a, body=point(2, 50_500, "08:36", fuel_l_manual=19))
    assert (late.status, late.json["position_result"], late.json["route_version"], late.json["fuel_estimate_l"]) == \
        (200, "noise", 2, 6), late.json
    after = (get(stand, tid), row(stand, tid),
             stand.sql("SELECT count(*) FROM outbox WHERE trip_id = %s", (tid,))[0][0])
    assert after == before
    assert after[0]["last_position"]["recorded_at"] == "2026-12-15T08:37:00+02:00"
    journal = stand.sql("SELECT result, noise_reason, fuel_l_manual FROM positions WHERE trip_id = %s AND seq = 2", (tid,))
    assert journal == [("noise", "order", 19.0)]  # kept in the journal, not applied
    stand.bus.purge()

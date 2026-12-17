"""Counterexamples of the Codex review of 753ead6 (B6, #7), live trip process, API vs trip_db.

D5  awaiting_selection after PlanReady v2, then fuel_l_manual=6: the list kept stations out of
    range (st-node-2001, 28.5 km, "11.97 l left") and PUT selected-stop accepted one
D6  a point stored before migration 0002 (response NULL), repeated after the upgrade: 500
D7  after off_route a fresh plan from here to ANOTHER destination was accepted and replaced it
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import psycopg
from conftest import (DESTINATION, TRIP_DIR, Service, on_line, plan_ready, schema_errors,
                      wait_ready)
from test_3_queue import get, missed_trip, until_inbox

import os
import subprocess
import sys

UPGRADE_DB = os.environ.get("TRIP_TEST_UPGRADE_DATABASE_URL", "")


def point(seq, along, hhmm, cross=10, **extra):
    lat, lon = on_line(along, cross)
    return {"seq": seq, "lat": lat, "lon": lon, "accuracy_m": 5,
            "recorded_at": f"2026-12-15T{hhmm}:00+02:00", **extra}


def waiting_for_selection(stand):
    """missed → PlanReady v2 applied → awaiting_selection v2 with st-node-240 at 240 000 − start."""
    tid, sm2 = missed_trip(stand)
    stand.bus.publish(plan_ready(sm2))
    assert until_inbox(stand, tid, 1)
    t = get(stand, tid)
    assert (t["status"], t["route_version"]) == ("awaiting_selection", 2) and t["candidates"]
    return tid, sm2


def test_d5_manual_fuel_after_the_plan_arrived_recalculates_and_blocks_the_old_list(stand):
    tid, sm2 = waiting_for_selection(stand)          # order: PlanReady first, correction second
    r = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                           body=point(3, sm2["position"]["along_m"] + 300, "10:33", fuel_l_manual=6))
    assert r.status == 202, r.json
    assert (r.json["status"], r.json["route_version"], r.json["candidates"], r.json["fuel_estimate_l"]) == \
        ("replanning", 3, [], 6)
    sm3 = stand.bus.stop_missed()
    assert schema_errors("StopMissed.v1", sm3) == [] and sm3["fuel"] == {"fuel_l": 6, "source": "manual"}
    sel = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                             body={"station_id": "st-node-240", "expected_route_version": 3})
    assert (sel.status, sel.code) == (409, "invalid_state")
    row = stand.sql("SELECT status, route_version, selected_station_id, fuel_base_l, fuel_source FROM trips"
                    " WHERE trip_id = %s", (tid,))[0]
    assert row == ("replanning", 3, None, 6.0, "manual")


def test_d5_manual_fuel_with_a_selected_station_recalculates(stand):
    plan_id = stand.new_plan()
    t = stand.trip.request("POST", "/v1/trips", tok=stand.a,
                           body={"plan_id": plan_id, "selected_station_id": "st-node-240"}).json
    r = stand.trip.request("POST", f"/v1/trips/{t['trip_id']}/positions", tok=stand.a,
                           body=point(1, 150_000, "09:40", fuel_l_manual=6))
    assert (r.status, r.json["status"], r.json["route_version"], r.json["selected_station_id"]) == \
        (202, "replanning", 2, None)
    sm = stand.bus.stop_missed()
    # no station was missed: the recalculation is for the new litres
    assert (sm["trigger"], sm["missed_station_id"], sm["fuel"]["fuel_l"]) == ("manual_retry", None, 6)


def test_d5_put_refuses_a_station_beyond_the_current_range(stand):
    # a list computed for more fuel than the trip has now (here: a plan for 20 l whose third
    # candidate would need 25 l) must not be selectable
    plan_id = stand.new_plan(fuel_l=20)
    t = stand.trip.request("POST", "/v1/trips", tok=stand.a, body={"plan_id": plan_id}).json
    bad = stand.trip.request("PUT", f"/v1/trips/{t['trip_id']}/selected-stop", tok=stand.a,
                             body={"station_id": "st-node-240", "expected_route_version": 1})
    assert (bad.status, bad.code) == (422, "validation_failed"), bad.json
    assert bad.json["errors"] == [{"field": "station_id", "code": "beyond_range"}]
    ok = stand.trip.request("PUT", f"/v1/trips/{t['trip_id']}/selected-stop", tok=stand.a,
                            body={"station_id": "st-node-170", "expected_route_version": 1})
    assert (ok.status, ok.json["status"]) == (200, "active")  # 20 − 170 × 0.07 = 8.1 l ≥ 5


def test_d6_points_stored_before_migration_0002_are_repeated_after_the_upgrade(stand, tmp_path):
    assert UPGRADE_DB, "run through make test"
    # 1. a trip with one point and one point that started a recalculation, by the current code
    tid, sm2 = missed_trip(stand)
    trip_json = stand.sql("SELECT to_jsonb(t)::text FROM trips t WHERE trip_id = %s", (tid,))[0][0]
    old_cols = ("trip_id, seq, lat, lon, accuracy_m, recorded_at, result, noise_reason, along_m,"
                " cross_track_m, fuel_l_manual, route_version, request_id, created_at")
    positions = stand.sql(f"SELECT {old_cols} FROM positions WHERE trip_id = %s ORDER BY seq", (tid,))
    outbox = stand.sql("SELECT to_jsonb(o)::text FROM outbox o WHERE trip_id = %s", (tid,))
    # 2. the database as d8e395c left it: migration 0001 only, rows in the 0001 shape
    only_0001 = Path(tempfile.mkdtemp())
    shutil.copy(TRIP_DIR / "migrations" / "0001_trips.sql", only_0001)

    def migrate(directory):
        proc = subprocess.run([sys.executable, "-m", "frp_platform.migrate", str(directory)], cwd=TRIP_DIR,
                              env={**os.environ, "SERVICE_NAME": "trip", "DATABASE_URL": UPGRADE_DB},
                              capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stdout + proc.stderr

    migrate(only_0001)
    with psycopg.connect(UPGRADE_DB, autocommit=True) as conn:
        cols = [r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns"
                                           " WHERE table_name = 'positions'").fetchall()]
        assert "response" not in cols  # the old shape
        conn.execute("INSERT INTO trips SELECT * FROM jsonb_populate_record(NULL::trips, %s::jsonb)", (trip_json,))
        for row in positions:
            conn.execute(f"INSERT INTO positions ({old_cols}) VALUES ({', '.join(['%s'] * 14)})", row)
        for (o,) in outbox:
            conn.execute("INSERT INTO outbox SELECT * FROM jsonb_populate_record(NULL::outbox, %s::jsonb)", (o,))
    # 3. upgrade (0002) and the new code on that database
    migrate(TRIP_DIR / "migrations")
    svc = Service({**stand.env, "DATABASE_URL": UPGRADE_DB}).start()
    try:
        wait_ready(svc)
        lat1, lon1 = on_line(170_500, 10)
        lat2, lon2 = on_line(170_800, 10)
        r1 = svc.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                         body={"seq": 1, "lat": lat1, "lon": lon1, "accuracy_m": 5,
                               "recorded_at": "2026-12-15T10:30:00+02:00"})
        r2 = svc.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                         body={"seq": 2, "lat": lat2, "lon": lon2, "accuracy_m": 5,
                               "recorded_at": "2026-12-15T10:31:00+02:00"})
        assert (r1.status, r1.json["position_result"]) == (200, "duplicate"), r1.json
        assert (r2.status, r2.json["position_result"], r2.json["route_version"]) == (202, "duplicate", 2), r2.json
        with psycopg.connect(UPGRADE_DB, autocommit=True) as conn:
            n = conn.execute("SELECT count(*), count(response) FROM positions WHERE trip_id = %s", (tid,)).fetchone()
            v = conn.execute("SELECT status, route_version FROM trips WHERE trip_id = %s", (tid,)).fetchone()
        assert n == (2, 0) and v == ("replanning", 2)  # nothing written by the repeats
    finally:
        svc.stop()


def test_d7_after_off_route_the_new_plan_keeps_the_destination(stand):
    stand.bus.purge()
    t = stand.trip.request("POST", "/v1/trips", tok=stand.a,
                           body={"plan_id": stand.new_plan(), "selected_station_id": "st-node-170"}).json
    tid = t["trip_id"]
    for seq, along, hhmm in ((1, 50_000, "08:35"), (2, 50_500, "08:36")):
        r = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a, body=point(seq, along, hhmm, cross=420))
    here = (r.json["last_position"]["lat"], r.json["last_position"]["lon"])
    elsewhere = {"lat": DESTINATION["lat"] + 0.5, "lon": DESTINATION["lon"]}   # ~55 km north
    fuel = r.json["fuel_estimate_l"]  # a plan is asked with the trip's current litres
    other = stand.new_plan(origin=here, start_offset=50_500, destination=elsewhere, fuel_l=fuel)
    bad = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                             body={"station_id": "st-node-170", "expected_route_version": 1, "plan_id": other})
    assert (bad.status, bad.code) == (422, "validation_failed"), bad.json
    assert bad.json["errors"] == [{"field": "plan_id", "code": "other_destination"}]
    dest = stand.sql("SELECT destination, status, route_version FROM trips WHERE trip_id = %s", (tid,))[0]
    assert dest == (DESTINATION, "off_route", 1)
    same = stand.new_plan(origin=here, start_offset=50_500, fuel_l=fuel)
    ok = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                            body={"station_id": "st-node-170", "expected_route_version": 1, "plan_id": same})
    assert (ok.status, ok.json["route_version"]) == (200, 2)
    assert stand.sql("SELECT destination FROM trips WHERE trip_id = %s", (tid,))[0][0] == DESTINATION

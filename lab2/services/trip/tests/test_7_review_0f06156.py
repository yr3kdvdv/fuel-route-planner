"""Counterexamples of the Codex review of 0f06156 (B6, #7): one chronology for the manual fuel and
the accepted GPS position. Live trip process, API compared with trip_db and the outbox.

D10 a trip written before migration 0003 (fuel_manual_at NULL, 6 l typed at 08:37): after the
    upgrade a late point (08:36, 19 l) created v3 with 19 l
D11 6 l typed at 08:37 on a noisy point (51 000 m), then the late but valid point of 08:36
    (50 500 m): 500 m were burnt a second time, 5.965 l instead of 6 l
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import psycopg
from conftest import TRIP_DIR, Service, on_line, plan_ready, wait_ready
from test_3_queue import get, until_inbox

UPGRADE_DB = os.environ.get("TRIP_TEST_UPGRADE2_DATABASE_URL", "")


def point(seq, along, hhmm, acc=8, **extra):
    lat, lon = on_line(along, 10)
    return {"seq": seq, "lat": lat, "lon": lon, "accuracy_m": acc,
            "recorded_at": f"2026-12-15T{hhmm}:00+02:00", **extra}


def six_litres_at_0837(stand, seq3_along):
    """seq 1 (08:35, 20 l), seq 3 (08:37, acc 85 → noise, 6 l) → v2 → no_suitable_stations."""
    stand.bus.purge()
    t = stand.trip.request("POST", "/v1/trips", tok=stand.a,
                           body={"plan_id": stand.new_plan(), "selected_station_id": "st-node-170"}).json
    tid, url = t["trip_id"], f"/v1/trips/{t['trip_id']}/positions"
    a = stand.trip.request("POST", url, tok=stand.a, body=point(1, 50_000, "08:35", fuel_l_manual=20))
    b = stand.trip.request("POST", url, tok=stand.a, body=point(3, seq3_along, "08:37", acc=85, fuel_l_manual=6))
    assert (a.status, b.status, b.json["position_result"], b.json["route_version"]) == (200, 202, "noise", 2)
    sm = stand.bus.stop_missed()
    stand.bus.publish(plan_ready(sm, plan_status="no_suitable_stations"))
    assert until_inbox(stand, tid, 1)
    t = get(stand, tid)
    assert (t["status"], t["route_version"], t["fuel_estimate_l"]) == ("no_suitable_stations", 2, 6)
    return tid, url


def state(stand, tid, db=None):
    with psycopg.connect(db or stand.env["DATABASE_URL"], autocommit=True) as conn:
        trip = conn.execute("SELECT status, route_version, fuel_base_l, fuel_source, fuel_manual_at"
                            " FROM trips WHERE trip_id = %s", (tid,)).fetchone()
        outbox = conn.execute("SELECT count(*) FROM outbox WHERE trip_id = %s", (tid,)).fetchone()[0]
    return trip, outbox


def test_d11_a_late_valid_point_does_not_burn_fuel_already_in_the_manual_value(stand):
    tid, url = six_litres_at_0837(stand, 51_000)
    before_trip, before_outbox = state(stand, tid)
    late = stand.trip.request("POST", url, tok=stand.a, body=point(2, 50_500, "08:36", fuel_l_manual=19))
    assert (late.status, late.json["position_result"], late.json["route_version"]) == (200, "accepted", 2), late.json
    assert late.json["fuel_estimate_l"] == 6, late.json["fuel_estimate_l"]        # not 5.965
    assert late.json["last_position"]["recorded_at"] == "2026-12-15T08:36:00+02:00"
    g = get(stand, tid)
    assert (g["status"], g["route_version"], g["fuel_estimate_l"], g["candidates"]) == \
        ("no_suitable_stations", 2, 6, [])
    after_trip, after_outbox = state(stand, tid)
    assert after_trip == before_trip and after_outbox == before_outbox == 1
    # the next point after 08:37 burns only what was driven after the manual value
    nxt = stand.trip.request("POST", url, tok=stand.a, body=point(4, 52_500, "08:39"))
    assert abs(nxt.json["fuel_estimate_l"] - (6 - 2000 * 7 / 100_000)) < 0.002, nxt.json["fuel_estimate_l"]
    stand.bus.purge()


def test_d10_trips_from_before_migration_0003_get_their_manual_time_back(stand):
    assert UPGRADE_DB, "run through make test"
    tid, url = six_litres_at_0837(stand, 50_000)
    trip_json = stand.sql("SELECT (to_jsonb(t) - 'fuel_manual_at')::text FROM trips t WHERE trip_id = %s", (tid,))[0][0]
    positions = stand.sql("SELECT to_jsonb(p)::text FROM positions p WHERE trip_id = %s", (tid,))
    outbox = stand.sql("SELECT to_jsonb(o)::text FROM outbox o WHERE trip_id = %s", (tid,))
    # the database as 75da5ee left it: migrations 0001 and 0002, no fuel_manual_at at all
    old = Path(tempfile.mkdtemp())
    for name in ("0001_trips.sql", "0002_position_answers.sql"):
        shutil.copy(TRIP_DIR / "migrations" / name, old)

    def migrate(directory):
        proc = subprocess.run([sys.executable, "-m", "frp_platform.migrate", str(directory)], cwd=TRIP_DIR,
                              env={**os.environ, "SERVICE_NAME": "trip", "DATABASE_URL": UPGRADE_DB},
                              capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stdout + proc.stderr

    migrate(old)
    with psycopg.connect(UPGRADE_DB, autocommit=True) as conn:
        conn.execute("INSERT INTO trips SELECT * FROM jsonb_populate_record(NULL::trips, %s::jsonb)", (trip_json,))
        for (p,) in positions:
            conn.execute("INSERT INTO positions SELECT * FROM jsonb_populate_record(NULL::positions, %s::jsonb)", (p,))
        for (o,) in outbox:
            conn.execute("INSERT INTO outbox SELECT * FROM jsonb_populate_record(NULL::outbox, %s::jsonb)", (o,))
    migrate(TRIP_DIR / "migrations")   # 0003 adds the column, the next ones restore its value
    restored, n_outbox = state(stand, tid, UPGRADE_DB)
    assert restored[:4] == ("no_suitable_stations", 2, 6.0, "manual")
    assert restored[4] is not None and restored[4].isoformat().startswith("2026-12-15T06:37:00"), restored[4]
    svc = Service({**stand.env, "DATABASE_URL": UPGRADE_DB}).start()
    try:
        wait_ready(svc)
        late = svc.request("POST", url, tok=stand.a, body=point(2, 50_000, "08:36", acc=85, fuel_l_manual=19))
        assert (late.status, late.json["position_result"], late.json["route_version"], late.json["fuel_estimate_l"]) == \
            (200, "noise", 2, 6), late.json
        g = svc.request("GET", f"/v1/trips/{tid}", tok=stand.a).json
        assert (g["status"], g["route_version"], g["candidates"]) == ("no_suitable_stations", 2, [])
        assert state(stand, tid, UPGRADE_DB) == (restored, n_outbox)
    finally:
        svc.stop()

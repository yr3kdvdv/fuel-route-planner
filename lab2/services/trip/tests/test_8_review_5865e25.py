"""Counterexample of the Codex review of 5865e25 (B6, #7): the rest of D11 — the moment PlanReady
arrives must not change the fuel. Live trip process, API compared with trip_db.

Same GPS in every case (consumption 7, reserve 5, selected st-node-170):
    seq 1 08:35 50 000 m acc 8  manual 20
    seq 3 08:37 51 000 m acc 85 manual 6     (noise, 6 l applied → v2 is recalculated)
    seq 2 08:36 50 500 m acc 8  manual 19    (late: 19 l ignored, valid point, base moves here)
    seq 4 08:39 52 500 m acc 8
Only the moment of the PlanReady v2 changes: A after seq 3, B after seq 2, C after seq 4.
Expected every time: 6 − 2 km × 0.07 = 5.86 l, one application of v2.
On 5865e25: A 5.86, B and C 5.825 — PlanReady rebuilt the base from the original snapshot.
"""
from __future__ import annotations

import pytest
from conftest import on_line, plan_ready
from test_3_queue import applications, get, until_inbox

GPS = [(1, 50_000, "08:35", 8, 20), (3, 51_000, "08:37", 85, 6), (2, 50_500, "08:36", 8, 19), (4, 52_500, "08:39", 8, None)]


def body(seq, along, hhmm, acc, manual):
    lat, lon = on_line(along, 10)
    b = {"seq": seq, "lat": lat, "lon": lon, "accuracy_m": acc, "recorded_at": f"2026-12-15T{hhmm}:00+02:00"}
    return b | ({"fuel_l_manual": manual} if manual is not None else {})


@pytest.mark.parametrize("answer_after", [3, 2, 4], ids=["A-after-seq3", "B-after-seq2", "C-after-seq4"])
def test_plan_ready_moment_does_not_change_the_fuel(stand, answer_after):
    stand.bus.purge()
    t = stand.trip.request("POST", "/v1/trips", tok=stand.a,
                           body={"plan_id": stand.new_plan(), "selected_station_id": "st-node-170"}).json
    tid, url = t["trip_id"], f"/v1/trips/{t['trip_id']}/positions"
    sm, last = None, None
    for g in GPS:
        last = stand.trip.request("POST", url, tok=stand.a, body=body(*g))
        assert last.status in (200, 202), last.json
        if g[0] == 3:
            sm = stand.bus.stop_missed()
            assert sm["fuel"] == {"fuel_l": 6, "source": "manual"} and sm["route_version"] == 2
        if g[0] == answer_after:
            before = get(stand, tid)["fuel_estimate_l"]
            stand.bus.publish(plan_ready(sm, plan_status="no_suitable_stations"))
            assert until_inbox(stand, tid, 1)
            after = get(stand, tid)
            # applying the answer alone never changes the litres (C: 5.859992 → 5.824987 before the fix)
            assert abs(after["fuel_estimate_l"] - before) < 0.001, (before, after["fuel_estimate_l"])
    final = get(stand, tid)
    assert (final["status"], final["route_version"]) == ("no_suitable_stations", 2)
    assert abs(final["fuel_estimate_l"] - 5.86) < 0.002, final["fuel_estimate_l"]
    assert applications(stand, tid) == [(2, "no_suitable_stations")]
    base, base_along, source = stand.sql("SELECT fuel_base_l, fuel_base_along_m, fuel_source FROM trips WHERE trip_id = %s",
                                         (tid,))[0]
    # the base is a real place on the current route: litres there minus what was driven since
    lp = final["last_position"]["along_m"]
    assert abs(base - (lp - base_along) * 7 / 100_000 - final["fuel_estimate_l"]) < 1e-6
    stand.bus.purge()

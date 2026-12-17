"""Codex review of f4f49a9 (B5, #6): D6 one profile version per plan, D7 the 8 s budget,
D8 no false inequality in the explanation. Reproductions of /private/tmp/frp6-verify probe.py.
"""
from __future__ import annotations

import concurrent.futures
import time

from conftest import PETROL_50, Service, assert_contract, fact, plan_body


def test_d8_explanation_compares_exact_litres(stand, tokens, contract):
    # 18.9999999 − 200 000 × 7 / 100 000 = 4.9999999 l < 5 l; the range is 199 999.998571… m.
    # Before: "…неокруглённым 200000.00 м < 200000 м" — false after rounding.
    r = stand.planner.request("POST", "/v1/plans", token=tokens["a"],
                              body=plan_body(fuel={"fuel_l": 18.9999999}))
    assert_contract(contract, "/v1/plans", "POST", r)
    e = next(x for x in r.json["excluded"] if x["station_id"] == "st-node-2001")
    assert e["reasons"] == ["below_reserve_at_arrival"]
    assert "4.9999999 л" in e["explanation"] and "меньше резерва 5 л" in e["explanation"]
    assert "200000.00 м < 200000 м" not in e["explanation"]
    assert " м < " not in e["explanation"]  # no rounded distance comparison at all
    fact("D8: 18.9999999 л, станция 200 км", "объяснение: 4.9999999 л меньше резерва 5 л", e["explanation"])


def _default_planner(stand) -> Service:
    """The planner with the contract's timeouts (routing 3 s, catalog and vehicle 2 s)."""
    env = {k: v for k, v in stand.planner_env.items() if not k.endswith("_TIMEOUT_S")}
    return Service("planner", env).start()


def _profile(stand, tokens) -> str:
    r = stand.vehicle.request("POST", "/v1/vehicles", token=tokens["a"], body={**PETROL_50, "label": "race"})
    assert r.status == 201, r.text
    return r.json["vehicle_id"]


def test_d7_budget_8_seconds_with_slow_dependencies(stand, tokens, contract):
    # Every dependency answers inside its own timeout: routing 2.6 s of 3, catalog and vehicle
    # 1.65 s of 2. Before: 3 vehicle calls in 4 waves → 8.567 s. Budget: 3 + 2 + 3 = 8 s.
    svc = _default_planner(stand)
    try:
        vid = _profile(stand, tokens)
        for name, delay in (("routing", 2.6), ("catalog", 1.65), ("vehicle", 1.65)):
            stand.proxy[name].mode, stand.proxy[name].delay = "slow", delay
        for body in (plan_body(vehicle=None, vehicle_id=vid), plan_body()):
            r = svc.request("POST", "/v1/plans", token=tokens["a"], body=body)
            assert_contract(contract, "/v1/plans", "POST", r)
            assert r.status == 200 and r.json["status"] == "stop_required", r.text
            assert r.elapsed < 8.0, r.elapsed
            fact("D7: routing 2.6 с, catalog 1.65 с, vehicle 1.65 с" + (" (vehicle_id)" if "vehicle_id" in body else ""),
                 "200 за < 8 с", f"{r.status} за {r.elapsed:.2f} с")
        counts = {n: sum(1 for p in stand.proxy[n].paths) for n in ("vehicle", "catalog")}
        assert counts == {"vehicle": 2, "catalog": 2}  # one vehicle call per plan
    finally:
        svc.stop()


def test_d6_profile_patched_during_the_calculation(stand, tokens, contract):
    # The profile changes from 7 to 4 l/100 km while the planner waits for catalog. The plan
    # must use one version: old (285 714 m, −3 l, stop_required) or new (500 000 m, 9 l,
    # reachable_without_stop) — never a mix (before: range 285 714 m with 9 l at the finish).
    svc = _default_planner(stand)  # catalog timeout 2 s > the 1 s delay
    try:
        _d6(stand, svc, tokens, contract)
    finally:
        svc.stop()


def _d6(stand, svc, tokens, contract):
    vid = _profile(stand, tokens)
    proxy = stand.proxy["catalog"]
    proxy.mode, proxy.delay = "slow", 1.0
    with concurrent.futures.ThreadPoolExecutor() as pool:
        pending = pool.submit(svc.request, "POST", "/v1/plans", token=tokens["a"],
                              body=plan_body(vehicle=None, vehicle_id=vid))
        deadline = time.monotonic() + 5
        while not proxy.paths and time.monotonic() < deadline:
            time.sleep(0.005)
        assert proxy.paths, "the planner never reached catalog"
        patch = stand.vehicle.request("PATCH", f"/v1/vehicles/{vid}", token=tokens["a"],
                                      body={"consumption_l_per_100km": 4})
        assert patch.status == 200
        r = pending.result()
    assert_contract(contract, "/v1/plans", "POST", r)
    p = r.json
    old = (p["fuel"]["range_m"], p["fuel"]["fuel_at_destination_l"], p["status"])
    assert old in ((285714.28571428574, -3, "stop_required"), (500000, 9, "reachable_without_stop")), old
    # every number of the plan agrees with that one version
    cons = 7 if old[2] == "stop_required" else 4
    for c in p["candidates"]:
        assert c["fuel_at_arrival_l"] == round(25 - c["distance_to_station_m"] / 100000 * cons, 9)
    fact("D6: PATCH расхода 7 → 4 во время расчёта", "одна версия профиля на весь план",
         f"range {old[0]:.0f} м, финиш {old[1]} л, {old[2]}")

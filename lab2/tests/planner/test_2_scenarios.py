"""B5 (#6) part 2: the driver's scenarios on the 400 km road from Iasi, real processes.

planner ↔ vehicle, routing (fixed graph, lab2/tests/planner/data/planner-graph.json) and
catalog (stations from planner-stations.json, loaded through its batch API). Petrol,
7 l/100 km, reserve 5 l, departure Tuesday 2026-12-15 08:00 Europe/Bucharest.

Hand-computed expectations (make_fixtures.py: main road 0.045 s/m, spurs):
  station      road km  detour s  25 l: left at arrival     hours at arrival (local)
  st-node-100   100.0     240     diesel only → fuel_type_mismatch
  st-node-120   120.0     780     16.6 l, detour 13 min     24/7
  st-node-150   150.0     300     14.5 l                    09:54:55.5, opens 10:00 → closed
  st-node-170   170.0     240     13.1 l                    10:09:25.5, 24/7
  st-node-999   (no road to the station: routing no_route)
  st-node-2001  200.0     240     11.0 l                    10:31:55.5, until 22:00
  st-node-2002  200.0     240     11.0 l                    same as 2001 → order by id
  st-node-210   210.0     240     10.3 l                    09:39:25.5 Budapest (UTC+1) → closed
  st-node-230   230.0     300      8.9 l                    "…; PH off" → unknown
  st-node-240   240.0     360      8.2 l                    no hours → unknown
  st-node-260   260.0     420      6.8 l                    06:00-22:00
  st-node-2857  285.7     300      5.001 l ≥ 5              24/7
  st-node-2858  285.8     300      4.994 l < 5              24/7
  st-node-330   330.0     300      1.9 l < 5                24/7
"""
from __future__ import annotations

import json
import uuid

import pytest

from conftest import (DESTINATION, ORIGIN, PETROL_50, USER_A, assert_contract, fact,
                      plan_body)

ORDER_25 = ["st-node-170", "st-node-2001", "st-node-2002", "st-node-230", "st-node-2857",
            "st-node-240", "st-node-260"]
ORDER_50 = ["st-node-170", "st-node-2001", "st-node-2002", "st-node-230", "st-node-2857",
            "st-node-2858", "st-node-330", "st-node-240", "st-node-260"]
EXCLUDED_25 = {"st-node-100": ["fuel_type_mismatch"], "st-node-120": ["detour_exceeds_limit"],
               "st-node-150": ["closed_at_arrival"], "st-node-999": ["below_reserve_at_arrival"],
               "st-node-210": ["closed_at_arrival"], "st-node-2858": ["below_reserve_at_arrival"],
               "st-node-330": ["below_reserve_at_arrival"]}


def post(stand, tokens, contract, body, *, who="a", rid=None):
    headers = {"X-Request-ID": rid} if rid else None
    r = stand.planner.request("POST", "/v1/plans", token=tokens[who], body=body, headers=headers)
    assert_contract(contract, "/v1/plans", "POST", r)
    return r


def ids(items):
    return [i["station_id"] for i in items]


def by_id(items):
    return {i["station_id"]: i for i in items}


def test_full_tank_reaches_finish_and_still_shows_stations(stand, tokens, contract):
    r = post(stand, tokens, contract, plan_body(fuel={"full_tank": True}))
    assert r.status == 200, r.text
    p = r.json
    assert p["status"] == "reachable_without_stop" and p["reason"] is None
    assert p["completeness"] == "complete" and p["unchecked_station_ids"] == []
    assert p["route"] == {"distance_m": 400000, "duration_s": 18000}
    # (50 − 5) / 7 × 100 000 = 642 857.14 m ≥ 400 000 m; 50 − 28 = 22 l at the finish
    assert p["fuel"]["fuel_l"] == 50 and p["fuel"]["fuel_at_destination_l"] == 22
    assert p["fuel"]["range_m"] == pytest.approx(642857.142857, abs=1e-6)
    assert p["display"]["range"] == "≈643 км" and "Доедете без заправки" in p["display"]["summary"]
    assert ids(p["candidates"]) == ORDER_50  # browsing, no stop is required
    assert all(c["after_refuel_reaches_destination"] for c in p["candidates"])
    assert "geometry" not in p["route"] and "constraints" not in p  # internal parts stay inside
    fact("50 л (полный бак), лимит 10 мин", "reachable_without_stop, 9 АЗС для просмотра, 22 л на финише",
         f"{p['status']}, {len(p['candidates'])} АЗС, {p['fuel']['fuel_at_destination_l']} л на финише")


def test_25_litres_needs_a_stop_with_several_options(stand, tokens, contract):
    r = post(stand, tokens, contract, plan_body())
    assert r.status == 200, r.text
    p = r.json
    assert p["status"] == "stop_required" and p["completeness"] == "complete"
    assert p["fuel"]["range_m"] == pytest.approx(285714.285714, abs=1e-6)
    assert p["fuel"]["fuel_at_destination_l"] == -3 and p["display"]["range"] == "≈286 км"
    assert ids(p["candidates"]) == ORDER_25 and len(p["candidates"]) >= 2
    assert [c["rank"] for c in p["candidates"]] == list(range(1, 8))
    assert {e["station_id"]: e["reasons"] for e in p["excluded"]} == EXCLUDED_25
    c = by_id(p["candidates"])["st-node-170"]
    assert c["distance_to_station_m"] == 170000 and c["duration_to_station_s"] == 7765.5
    assert c["detour_s"] == 240 and c["base_duration_s"] == 18000
    assert c["duration_via_station_s"] == 18240 and c["distance_via_station_m"] == 400200
    assert c["fuel_at_arrival_l"] == 13.1 and c["after_refuel_reaches_destination"] is True
    assert c["arrival_at"].startswith("2026-12-15T10:09:25.5") and c["arrival_at"].endswith("+02:00")
    assert c["hours_status"] == "open" and c["warnings"] == []
    assert c["display"] == {"distance": "170.0 км", "fuel_at_arrival": "≈13.1 л", "detour": "+4 мин",
                            "arrival_local": "10:09", "hours": "круглосуточно"}
    assert "Достижима" in c["explanation"] and "объезд 4 мин из 10" in c["explanation"]
    # the catalog's straight-line numbers are only for the corridor, not for reachability
    assert c["offset_along_route_m"] == pytest.approx(169_900, abs=200)
    assert c["distance_from_line_m"] == pytest.approx(200, abs=5)
    fact("25 л, лимит 10 мин", "stop_required, ≥2 АЗС, первая st-node-170: 170.0 км, +4 мин, ≈13.1 л, 10:09",
         f"{p['status']}, {len(p['candidates'])} АЗС, первая {c['station_id']}: {c['display']['distance']}, "
         f"{c['display']['detour']}, {c['display']['fuel_at_arrival']}, {c['display']['arrival_local']}")


def test_reserve_boundary_is_decided_before_rounding(stand, tokens, contract):
    p = post(stand, tokens, contract, plan_body()).json
    ok, low = by_id(p["candidates"])["st-node-2857"], by_id(p["excluded"])["st-node-2858"]
    # 25 − 285.7 × 0.07 = 5.001 ≥ 5; 25 − 285.8 × 0.07 = 4.994 < 5 (both "≈5.0 л" on screen)
    assert ok["fuel_at_arrival_l"] == 5.001 and ok["display"]["fuel_at_arrival"] == "≈5.0 л"
    assert low["fuel_at_arrival_l"] == 4.994
    assert low["display"] == {"distance": "285.8 км", "fuel_at_arrival": "≈5.0 л (ниже резерва)"}
    # the decision is told as the exact litre comparison, not as a rounded distance one (D8)
    assert "останется 4.994 л, это меньше резерва 5 л" in low["explanation"]
    fact("граница резерва, 25 л", "285.7 км → 5.001 л допущена; 285.8 км → 4.994 л исключена",
         f"2857: {ok['fuel_at_arrival_l']} л кандидат; 2858: {low['fuel_at_arrival_l']} л {low['reasons']}")


@pytest.mark.parametrize("limit, kept", [(10, False), (13, True)])
def test_station_near_road_with_long_access(stand, tokens, contract, limit, kept):
    p = post(stand, tokens, contract, plan_body(max_detour_min=limit)).json
    if kept:
        c = by_id(p["candidates"])["st-node-120"]
        assert c["detour_s"] == 780 and c["rank"] == len(p["candidates"])  # largest detour last
    else:
        e = by_id(p["excluded"])["st-node-120"]
        assert e["reasons"] == ["detour_exceeds_limit"] and e["detour_s"] == 780
        assert e["distance_from_line_m"] == pytest.approx(150, abs=5)
        assert "13 мин" in e["explanation"] and "лимите 10 мин" in e["explanation"]
    fact(f"st-node-120: 150 м от трассы, объезд 780 с, лимит {limit} мин",
         "кандидат" if kept else "detour_exceeds_limit",
         "кандидат" if kept else by_id(p["excluded"])["st-node-120"]["reasons"][0])


def test_fuel_hours_and_local_time(stand, tokens, contract):
    p = post(stand, tokens, contract, plan_body()).json
    ex, cand = by_id(p["excluded"]), by_id(p["candidates"])
    assert "distance_to_station_m" not in ex["st-node-100"]  # filtered before routing
    assert ex["st-node-150"]["hours_status"] == "closed"
    assert "09:54" in ex["st-node-150"]["explanation"] and "10:00" in ex["st-node-150"]["explanation"]
    # same arrival moment, but the station lives in Europe/Budapest (UTC+1): 09:39 local
    assert ex["st-node-210"]["arrival_at"].startswith("2026-12-15T09:39:25.5")
    assert ex["st-node-210"]["arrival_at"].endswith("+01:00")
    for sid in ("st-node-230", "st-node-240"):
        assert cand[sid]["hours_status"] == "unknown" and cand[sid]["warnings"] == ["hours_unknown"]
        assert cand[sid]["display"]["hours"] == "график неизвестен"
    assert cand["st-node-240"]["opening_hours"] is None and cand["st-node-240"]["brand"] is None
    assert "недостижима по дорогам" in ex["st-node-999"]["explanation"]
    fact("топливо/график", "100 дизель исключена; 150 и 210 закрыты к приезду; 230, 240 «график неизвестен»",
         f"100 {ex['st-node-100']['reasons']}, 150 {ex['st-node-150']['reasons']}, "
         f"210 {ex['st-node-210']['reasons']}, 230/240 {cand['st-node-240']['warnings']}")


def test_repeat_gives_same_order_and_numbers(stand, tokens, contract):
    first = post(stand, tokens, contract, plan_body()).json
    second = post(stand, tokens, contract, plan_body()).json
    assert first["plan_id"] != second["plan_id"]
    strip = lambda p: {k: v for k, v in p.items() if k not in ("plan_id", "created_at")}  # noqa: E731
    assert strip(first) == strip(second)
    assert ids(first["candidates"])[1:3] == ["st-node-2001", "st-node-2002"]  # tie → station_id
    fact("повтор запроса 25 л", "тот же порядок, равные 2001/2002 по id",
         " ".join(i[8:] for i in ids(second["candidates"])))


def test_small_tank_after_refuel_warning(stand, tokens, contract):
    # Tank 20 l full: (20 − 5) / 7 × 100 000 = 214 285.71 m after any refuel.
    # st-170: rest 400.2 − 170 = 230.2 km > 214.29 → warning; st-200x: 200.2 km → fine.
    body = plan_body(vehicle={"fuel_type": "petrol", "tank_l": 20, "consumption_l_per_100km": 7},
                     fuel={"full_tank": True})
    p = post(stand, tokens, contract, body).json
    assert p["status"] == "stop_required"
    assert ids(p["candidates"]) == ["st-node-170", "st-node-2001", "st-node-2002"]
    c170, c200 = p["candidates"][0], p["candidates"][1]
    assert c170["after_refuel_reaches_destination"] is False
    assert c170["warnings"] == ["refuel_not_enough_to_destination"]
    assert "до финиша не хватит" in c170["explanation"]
    assert c200["after_refuel_reaches_destination"] is True and c200["fuel_at_arrival_l"] == 6
    fact("бак 20 л полный", "170: после заправки до финиша не хватит; 2001: хватит",
         f"170 {c170['after_refuel_reaches_destination']}, 2001 {c200['after_refuel_reaches_destination']}")


def test_no_suitable_stations_is_an_answer(stand, tokens, contract):
    p = post(stand, tokens, contract, plan_body(fuel={"fuel_l": 6})).json
    assert p["status"] == "no_suitable_stations" and p["completeness"] == "complete"
    assert p["candidates"] == [] and p["reason"]["code"] == "all_beyond_range"
    assert "резерва 5 л" in p["reason"]["message"] and p["display"]["range"] == "≈14 км"
    fact("6 л", "200 no_suitable_stations, all_beyond_range", f"200 {p['status']}, {p['reason']['code']}")


def test_profile_owner_and_percent(stand, tokens, contract):
    r = stand.vehicle.request("POST", "/v1/vehicles", token=tokens["a"],
                              body={**PETROL_50, "label": "test"})
    assert r.status == 201, r.text
    vid = r.json["vehicle_id"]
    body = plan_body(vehicle=None, vehicle_id=vid, fuel={"fuel_pct": 50})
    stand.proxy["vehicle"].reset()
    mine = post(stand, tokens, contract, body)
    assert mine.status == 200 and ids(mine.json["candidates"]) == ORDER_25  # 50 % of 50 l = 25 l
    assert mine.json["fuel"]["fuel_l"] == 25
    assert stand.proxy["vehicle"].headers[-1]["x-on-behalf-of"] == USER_A
    assert stand.proxy["vehicle"].headers[-1]["authorization"].startswith("Bearer ")
    foreign = post(stand, tokens, contract, body, who="b")
    assert foreign.status == 404 and foreign.code == "vehicle_not_found"
    fact("vehicle_id A, 50 %", "владелец A: 200 как 25 л; пользователь B: 404 vehicle_not_found",
         f"A {mine.status}, B {foreign.status} {foreign.code}")


def test_plan_is_stored_and_owned(stand, tokens, contract):
    created = post(stand, tokens, contract, plan_body()).json
    pid = created["plan_id"]
    got = stand.planner.request("GET", f"/v1/plans/{pid}", token=tokens["a"])
    assert_contract(contract, "/v1/plans/{plan_id}", "GET", got)
    assert got.status == 200 and got.json == created
    for path, token in ((f"/v1/plans/{pid}", tokens["b"]), (f"/v1/plans/{uuid.uuid4()}", tokens["a"])):
        r = stand.planner.request("GET", path, token=token)
        assert r.status == 404 and r.code == "plan_not_found"
    assert any("owner_mismatch" in str(l.get("message")) for l in stand.planner.log_lines())
    internal = stand.planner.request("GET", f"/internal/v1/plans/{pid}", token=tokens["trip"],
                                     headers={"X-On-Behalf-Of": USER_A})
    assert_contract(contract, "/internal/v1/plans/{plan_id}", "GET", internal)
    body = internal.json
    assert body["constraints"] == {"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": 7,
                                   "reserve_l": 5, "max_detour_min": 10, "timezone": "Europe/Bucharest"}
    assert body["destination"] == DESTINATION and body["route"]["geometry"]["coordinates"][0] == [
        ORIGIN["lon"], ORIGIN["lat"]]
    cases = {"без X-On-Behalf-Of": ({}, tokens["trip"], 400, "on_behalf_of_required"),
             "чужой владелец": ({"X-On-Behalf-Of": "someone-else"}, tokens["trip"], 404, "plan_not_found"),
             "svc:import не в allowlist": ({"X-On-Behalf-Of": USER_A}, tokens["import"], 403,
                                           "on_behalf_not_allowed"),
             "токен пользователя": ({"X-On-Behalf-Of": USER_A}, tokens["a"], 401, "token_invalid")}
    for name, (headers, token, status, code) in cases.items():
        r = stand.planner.request("GET", f"/internal/v1/plans/{pid}", token=token, headers=headers)
        assert (r.status, r.code) == (status, code), name
        assert_contract(contract, "/internal/v1/plans/{plan_id}", "GET", r)


def test_planner_and_vehicle_agree_on_fuel_at_arrival(stand, tokens, contract):
    # The planner computes litres at each station itself (budget: no second vehicle call).
    # The same distances through vehicle's own /v1/range must give the same litres and verdicts.
    p = post(stand, tokens, contract, plan_body()).json
    routed = [i for i in p["candidates"] + p["excluded"] if "fuel_at_arrival_l" in i]
    r = stand.vehicle.request("POST", "/v1/range", token=tokens["a"], body={
        **PETROL_50, "reserve_l": 5, "fuel": {"fuel_l": 25},
        "distances_m": [i["distance_to_station_m"] for i in routed]})
    assert r.status == 200, r.text
    for item, arrival in zip(routed, r.json["arrivals"]):
        assert item["fuel_at_arrival_l"] == arrival["fuel_at_arrival_l"], item["station_id"]
        below = "below_reserve_at_arrival" in item.get("reasons", [])
        assert below is (not arrival["reachable"]), item["station_id"]


def test_request_id_travels_through_all_dependencies(stand, tokens, contract):
    rid = str(uuid.uuid4())
    r = post(stand, tokens, contract, plan_body(), rid=rid)
    assert r.status == 200 and r.headers["X-Request-ID"] == rid
    for name in ("vehicle", "routing", "catalog"):
        seen = [h.get("x-request-id") for h in stand.proxy[name].headers]
        assert seen and set(seen) == {rid}, name
    for svc in (stand.planner, stand.vehicle, stand.routing, stand.catalog):
        lines = [l for l in svc.log_lines() if l.get("request_id") == rid]
        assert lines, svc.name
        assert all({"timestamp", "service", "level", "request_id", "message"} <= set(l) for l in lines)
    created = [l for l in stand.planner.log_lines() if l.get("request_id") == rid
               and str(l.get("message", "")).startswith("plan_created")]
    assert created and "status=stop_required" in created[0]["message"]
    fact("сквозной X-Request-ID", "один id в planner, vehicle, routing, catalog",
         f"{rid[:8]}… во всех 4 журналах")


def test_profile_is_planned_as_vehicle_publishes_it(stand, tokens, contract):
    # Decision of the lead after Codex review of f4f49a9 (D6, D7): the planner asks vehicle
    # once and plans the whole route on that one answer. vehicle stores 7.0000000000000001
    # exactly but publishes the JSON double 7.0 (also in GET /v1/vehicles/{id}); the plan
    # uses 7.0 — what the driver sees in the profile. 19 l: at 200 000 m exactly 5 l are left.
    # Manual input keeps its full precision (test_5_review_312faa7, D1).
    raw = json.dumps({"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": "C",
                      "label": "exact"}).replace('"C"', "7.0000000000000001").encode()
    r = stand.vehicle.request("POST", "/v1/vehicles", token=tokens["a"], raw=raw)
    assert r.status == 201, r.text
    shown = stand.vehicle.request("GET", f"/v1/vehicles/{r.json['vehicle_id']}", token=tokens["a"])
    assert shown.json["consumption_l_per_100km"] == 7.0
    body = plan_body(vehicle=None, vehicle_id=r.json["vehicle_id"], fuel={"fuel_l": 19})
    stand.proxy["vehicle"].reset()
    created = post(stand, tokens, contract, body).json
    internal = stand.planner.request("GET", f"/internal/v1/plans/{created['plan_id']}", token=tokens["trip"],
                                     headers={"X-On-Behalf-Of": USER_A}).json
    assert internal["constraints"]["consumption_l_per_100km"] == shown.json["consumption_l_per_100km"]
    cand = by_id(created["candidates"])
    assert cand["st-node-2001"]["fuel_at_arrival_l"] == 5 and "ровно резерв" in cand["st-node-2001"]["explanation"]
    assert [h.get("x-on-behalf-of") for h in stand.proxy["vehicle"].headers] == [USER_A]  # one call
    fact("профиль: хранится 7.0000000000000001, vehicle показывает 7.0; 19 л",
         "план по 7.0 (как видит водитель), один вызов vehicle",
         f"расход в плане {internal['constraints']['consumption_l_per_100km']}, 2001: "
         f"{cand['st-node-2001']['fuel_at_arrival_l']} л, вызовов vehicle {len(stand.proxy['vehicle'].headers)}")

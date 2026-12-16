"""Fixed-data adapter (ROUTING_ENGINE=fixture): the checkable example first.

Expected values come from the contract example lab2/contracts/examples/detours-post-180-193.json,
not from the fixture graph: the service computes them by Dijkstra over the graph edges.
"""
from __future__ import annotations

import math

from conftest import assert_contract, record

DETOURS, ROUTES = "/internal/v1/detours", "/internal/v1/routes"
JUNCTION = {"station_id": "st-junction-demo", "location": {"lat": 46.063, "lon": 27.293442}}
ISLAND = {"station_id": "st-island-demo", "location": {"lat": 46.9, "lon": 27.0}}


def test_180_193_gives_13_minutes(fixture_svc, tokens, contract, example_180_193):
    req = example_180_193["request"]
    resp = fixture_svc.request("POST", DETOURS, token=tokens["planner"], body=req["body"],
                               headers={"X-Request-ID": req["headers"]["X-Request-ID"]})
    assert resp.status == 200, resp.text
    assert_contract(contract, DETOURS, "POST", resp)
    assert resp.headers["X-Request-ID"] == req["headers"]["X-Request-ID"]
    # The whole answer equals the contract example: base, leg to the station, total via it.
    assert resp.json == example_180_193["response"]["body"]

    base_s = resp.json["base"]["duration_s"]
    r = resp.json["results"][0]
    # Units: seconds -> minutes only for people; the decision uses unrounded seconds.
    assert (base_s / 60, r["duration_via_station_s"] / 60, r["detour_s"] / 60) == (180, 193, 13)
    assert r["detour_s"] == r["duration_via_station_s"] - base_s == 780
    assert r["distance_to_station_m"] / 1000 == 130 and r["duration_to_station_s"] / 60 == 102
    # What the planner will do with it (B5 implements the filter; here only the contract
    # rule detour_s <= max_detour_min * 60 is replayed on the routing answer).
    for d in example_180_193["expected_planner_decisions"]:
        assert (r["detour_s"] <= d["max_detour_min"] * 60) is d["included"], d
    record("fixture", "detours 180/193",
           "base 10800 s, via 11580 s, detour 780 s = 13 мин; лимит 10 → нет, 13 → да",
           f"base {base_s} s, via {r['duration_via_station_s']} s, detour {r['detour_s']} s"
           f" = {r['detour_s'] / 60:g} мин; to station {r['distance_to_station_m']} m / "
           f"{r['duration_to_station_s']} s")


def test_repeatable(fixture_svc, tokens, example_180_193):
    body = example_180_193["request"]["body"]
    answers = {str(fixture_svc.request("POST", DETOURS, token=tokens["planner"], body=body).json)
               for _ in range(3)}
    assert len(answers) == 1


def test_route_base(fixture_svc, tokens, contract, example_180_193):
    body = {k: example_180_193["request"]["body"][k] for k in ("origin", "destination")}
    resp = fixture_svc.request("POST", ROUTES, token=tokens["planner"], body=body)
    assert resp.status == 200, resp.text
    assert_contract(contract, ROUTES, "POST", resp)
    assert (resp.json["distance_m"], resp.json["duration_s"]) == (200000, 10800)
    coords = resp.json["geometry"]["coordinates"]
    assert coords[0] == [27.6014, 47.1585] and coords[-1] == [27.183, 45.696]  # [lon, lat]


def _to_line_m(point, line):
    """Shortest straight-line distance (m) from point {lat, lon} to a [[lon, lat], ...] line,
    local equirectangular projection (enough at a few km)."""
    lat0 = math.radians(point["lat"])
    kx, ky = 111_320 * math.cos(lat0), 110_574
    px, py = point["lon"] * kx, point["lat"] * ky
    best = math.inf
    for (x1, y1), (x2, y2) in zip(line, line[1:]):
        ax, ay, bx, by = x1 * kx, y1 * ky, x2 * kx, y2 * ky
        dx, dy = bx - ax, by - ay
        t = 0 if dx == dy == 0 else max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
        best = min(best, math.hypot(px - (ax + t * dx), py - (ay + t * dy)))
    return best


def test_junction_straight_line_vs_road(fixture_svc, tokens, example_180_193):
    """Station 150 m from the motorway, on the opposite carriageway: close by straight line,
    long by road (U-turn at the next exit). Compared before any rounding."""
    od = {k: example_180_193["request"]["body"][k] for k in ("origin", "destination")}
    line = fixture_svc.request("POST", ROUTES, token=tokens["planner"], body=od).json["geometry"]["coordinates"]
    resp = fixture_svc.request("POST", DETOURS, token=tokens["planner"],
                               body={**od, "stations": [JUNCTION]})
    r = resp.json["results"][0]
    straight = _to_line_m(JUNCTION["location"], line)
    assert 140 < straight < 160
    assert r["status"] == "ok" and r["detour_s"] == 1260  # 21 min for a station "on the road"
    assert r["distance_via_station_m"] - resp.json["base"]["distance_m"] == 21500
    record("fixture", "развязка st-junction-demo",
           "по прямой до линии ≈150 м, объезд по дорогам ≫ 0",
           f"по прямой {straight:.1f} м, объезд {r['detour_s']} s = {r['detour_s'] / 60:g} мин, "
           f"+{r['distance_via_station_m'] - resp.json['base']['distance_m']:g} м пути")


def test_station_without_road_link_is_no_route(fixture_svc, tokens, example_180_193):
    od = {k: example_180_193["request"]["body"][k] for k in ("origin", "destination")}
    st = example_180_193["request"]["body"]["stations"][0]
    resp = fixture_svc.request("POST", DETOURS, token=tokens["planner"],
                               body={**od, "stations": [ISLAND, st]})
    assert resp.status == 200, resp.text
    island, ok = resp.json["results"]
    assert island == {"station_id": "st-island-demo", "status": "no_route"}  # no numbers at all
    assert ok["status"] == "ok" and ok["detour_s"] == 780  # order of the request kept
    record("fixture", "станция без связи с графом", "status=no_route, без чисел", str(island))


def test_route_without_path_is_404_no_route(fixture_svc, tokens, contract):
    body = {"origin": {"lat": 47.1585, "lon": 27.6014}, "destination": ISLAND["location"]}
    resp = fixture_svc.request("POST", ROUTES, token=tokens["planner"], body=body)
    assert resp.status == 404 and resp.code == "no_route", resp.text
    assert_contract(contract, ROUTES, "POST", resp)
    record("fixture", "routes: нет связи", "404 no_route", f"{resp.status} {resp.code}")


def test_point_outside_graph_is_no_route(fixture_svc, tokens, contract):
    body = {"origin": {"lat": 47.1585, "lon": 27.6014}, "destination": {"lat": 44.4268, "lon": 26.1025}}
    resp = fixture_svc.request("POST", ROUTES, token=tokens["planner"], body=body)
    assert resp.status == 404 and resp.code == "no_route", resp.text
    det = fixture_svc.request("POST", DETOURS, token=tokens["planner"],
                              body={**body, "stations": [JUNCTION]})
    # Detours without a base route have no reference: 422 no_route, as planner's no_route.
    assert det.status == 422 and det.code == "no_route", det.text
    assert_contract(contract, DETOURS, "POST", det)

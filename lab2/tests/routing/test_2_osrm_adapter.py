"""OSRM adapter (ROUTING_ENGINE=osrm) against a fake OSRM: answer mapping and the three
different failures - no path, engine down, engine too slow. The real OSRM run is separate
(lab2/tests/routing/osrm-live.sh)."""
from __future__ import annotations

import time

from conftest import FakeOsrm, assert_contract, new_request_id, record

DETOURS, ROUTES = "/internal/v1/detours", "/internal/v1/routes"
O, D = {"lat": 47.1585, "lon": 27.6014}, {"lat": 45.696, "lon": 27.183}


def st(i: int, lon: float = 26.9):
    return {"station_id": f"st-node-{i}", "location": {"lat": 46.5, "lon": lon + i / 1000}}


def key(point) -> str:
    return f"{point['lon']!r},{point['lat']!r}"


def test_osrm_answer_mapped_unrounded(stub_svc, tokens, contract):
    resp = stub_svc.request("POST", DETOURS, token=tokens["planner"],
                            body={"origin": O, "destination": D, "stations": [st(1)]})
    assert resp.status == 200, resp.text
    assert_contract(contract, DETOURS, "POST", resp)
    r = resp.json["results"][0]
    assert resp.json["base"] == {"distance_m": 200000.4, "duration_s": 10800.1}
    # First leg = to the station; total = via the station (not the sum of rounded parts).
    assert (r["distance_to_station_m"], r["duration_to_station_s"]) == (130000.2, 6120.1)
    assert (r["distance_via_station_m"], r["duration_via_station_s"]) == (206500.5, 11580.3)
    assert 11580.3 - 10800.1 != 780.2          # binary float trap ...
    assert r["detour_s"] == 780.2              # ... avoided: decimal difference of JSON numbers
    # Coordinates go to OSRM as lon,lat in request order: origin; station; destination.
    via = [c for c in FakeOsrm.calls if c.count(";") == 2][0]
    assert f"/route/v1/driving/{key(O)};{key(st(1)['location'])};{key(D)}?" in via
    assert "overview=full" in via and "geometries=geojson" in via
    record("osrm-stub", "ответ OSRM 11580.3 − 10800.1", "detour_s = 780.2 (не 780.1999…)",
           f"detour_s = {r['detour_s']!r}")


def test_route_geometry(stub_svc, tokens, contract):
    resp = stub_svc.request("POST", ROUTES, token=tokens["planner"], body={"origin": O, "destination": D})
    assert resp.status == 200, resp.text
    assert_contract(contract, ROUTES, "POST", resp)
    assert resp.json["geometry"]["coordinates"] == [[27.6014, 47.1585], [27.183, 45.696]]


def test_no_route_vs_off_graph_vs_far_snap(stub_svc, tokens, contract):
    for mode in ("noroute", "nosegment", "far"):
        FakeOsrm.modes = {key(D): mode}
        resp = stub_svc.request("POST", ROUTES, token=tokens["planner"], body={"origin": O, "destination": D})
        assert resp.status == 404 and resp.code == "no_route", (mode, resp.text)
        assert_contract(contract, ROUTES, "POST", resp)
        det = stub_svc.request("POST", DETOURS, token=tokens["planner"],
                               body={"origin": O, "destination": D, "stations": [st(1)]})
        assert det.status == 422 and det.code == "no_route", (mode, det.text)
    record("osrm-stub", "NoRoute / NoSegment / точка в 5 км от дороги",
           "routes 404 no_route, detours 422 no_route", "совпало для всех трёх")


def test_engine_error_is_502(stub_svc, tokens, contract):
    for mode in ("error500", "notjson"):
        FakeOsrm.modes = {key(D): mode}
        resp = stub_svc.request("POST", ROUTES, token=tokens["planner"], body={"origin": O, "destination": D})
        assert resp.status == 502 and resp.code == "osrm_error", (mode, resp.text)
        assert_contract(contract, ROUTES, "POST", resp)
        assert "127.0.0.1" not in resp.text and "html" not in resp.text  # no internal details


def test_engine_timeout_is_504_within_limit(stub_svc, tokens, contract):
    FakeOsrm.modes = {key(D): "slow"}  # answers after 3.5 s, limit OSRM_TIMEOUT_S=1.0
    resp = stub_svc.request("POST", ROUTES, token=tokens["planner"], body={"origin": O, "destination": D})
    assert resp.status == 504 and resp.code == "osrm_timeout", resp.text
    assert_contract(contract, ROUTES, "POST", resp)
    assert resp.elapsed < 2.0, resp.elapsed
    record("osrm-stub", "OSRM отвечает через 3.5 с, лимит 1.0 с", "504 osrm_timeout < 2 с",
           f"{resp.status} {resp.code} за {resp.elapsed:.2f} с")


def test_per_station_statuses_and_parallel_budget(stub_svc, tokens, contract):
    """One bad station does not spoil the others; slow stations run in parallel, so 25
    stations with 3 slow ones still answer in about one timeout, not three."""
    stations = [st(i) for i in range(25)]
    FakeOsrm.modes = {key(stations[1]["location"]): "noroute",
                      key(stations[2]["location"]): "error500",
                      key(stations[3]["location"]): "slow", key(stations[4]["location"]): "slow",
                      key(stations[5]["location"]): "slow"}
    started = time.monotonic()
    resp = stub_svc.request("POST", DETOURS, token=tokens["planner"],
                            body={"origin": O, "destination": D, "stations": stations})
    elapsed = time.monotonic() - started
    assert resp.status == 200, resp.text
    assert_contract(contract, DETOURS, "POST", resp)
    statuses = [r["status"] for r in resp.json["results"]]
    assert [r["station_id"] for r in resp.json["results"]] == [s["station_id"] for s in stations]
    assert statuses[:6] == ["ok", "no_route", "error", "timeout", "timeout", "timeout"]
    assert statuses[6:] == ["ok"] * 19
    assert all(set(r) == {"station_id", "status"} for r in resp.json["results"][1:6])
    assert elapsed < 2.0, elapsed  # 1.0 s limit per call, all in parallel
    record("osrm-stub", "25 станций: no_route, error, 3× медленные",
           "200, статусы по станциям, ≈1 таймаут по времени",
           f"{statuses[:6]} + 19×ok за {elapsed:.2f} с")


def test_base_timeout_and_error_in_detours(stub_svc, tokens, contract):
    # Every request contains the origin, so the base route fails; the answer must be the
    # base route's failure (no reference for any detour), not 200 with timeouts.
    FakeOsrm.modes = {key(O): "slow"}
    resp = stub_svc.request("POST", DETOURS, token=tokens["planner"],
                            body={"origin": O, "destination": D, "stations": [st(1)]})
    assert resp.status == 504 and resp.code == "osrm_timeout", resp.text
    assert_contract(contract, DETOURS, "POST", resp)
    FakeOsrm.modes = {key(O): "error500"}
    resp = stub_svc.request("POST", DETOURS, token=tokens["planner"],
                            body={"origin": O, "destination": D, "stations": [st(1)]})
    assert resp.status == 502 and resp.code == "osrm_error", resp.text


def test_engine_down(dead_svc, tokens, contract):
    rid = new_request_id()
    resp = dead_svc.request("POST", ROUTES, token=tokens["planner"],
                            body={"origin": O, "destination": D}, headers={"X-Request-ID": rid})
    assert resp.status == 502 and resp.code == "osrm_error", resp.text
    assert_contract(contract, ROUTES, "POST", resp)
    assert resp.json["request_id"] == rid
    ready = dead_svc.request("GET", "/ready")
    assert ready.status == 503 and ready.json["checks"] == {"osrm": "down"}, ready.text
    assert dead_svc.request("GET", "/health").status == 200  # the process itself is alive
    line = [l for l in dead_svc.log_lines() if l.get("message") == "osrm_error"][-1]
    assert line["request_id"] == rid and line["code"] == "osrm_error"
    record("osrm-dead", "OSRM не запущен", "502 osrm_error, /ready 503 osrm=down, /health 200",
           f"{resp.status} {resp.code}, /ready {ready.status} {ready.json['checks']}")

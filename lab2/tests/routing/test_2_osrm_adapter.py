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


# --- review round 1 (Codex, d0b311b) --------------------------------------------------------

def test_d1_ok_with_broken_body_is_station_error_not_500(stub_svc, tokens, contract):
    """D1: OSRM code=Ok with legs=[] for the second station used to give IndexError -> 500.
    Every broken shape is now an engine error: status error for that station, 200 overall."""
    for mode in ("nolegs", "onelegs", "negleg", "strleg", "nogeom"):
        FakeOsrm.modes = {key(st(2)["location"]): mode}
        resp = stub_svc.request("POST", DETOURS, token=tokens["planner"],
                                body={"origin": O, "destination": D, "stations": [st(1), st(2)]})
        assert resp.status == 200, (mode, resp.text)
        assert_contract(contract, DETOURS, "POST", resp)
        assert [r["status"] for r in resp.json["results"]] == ["ok", "error"], mode
        assert resp.json["results"][0]["detour_s"] == 780.2
        assert resp.json["results"][1] == {"station_id": "st-node-2", "status": "error"}
    record("osrm-stub", "D1: code=Ok, legs=[] / 1 участок / −1 м / строка / пустая линия у 2-й АЗС",
           "200, статусы ok и error", "200, ['ok', 'error'] для всех пяти форм")


def test_d1_broken_base_body_is_502(stub_svc, tokens, contract):
    for mode in ("nolegs", "negleg", "nogeom"):
        FakeOsrm.modes = {key(O): mode}
        resp = stub_svc.request("POST", ROUTES, token=tokens["planner"], body={"origin": O, "destination": D})
        assert resp.status == 502 and resp.code == "osrm_error", (mode, resp.text)
        assert_contract(contract, ROUTES, "POST", resp)
        det = stub_svc.request("POST", DETOURS, token=tokens["planner"],
                               body={"origin": O, "destination": D, "stations": [st(1)]})
        assert det.status == 502 and det.code == "osrm_error", (mode, det.text)


def test_d2_ready_checks_status_and_code(stub_svc):
    """D2: HTTP 500 {"code": "InternalError"} used to count as up. Only 200 Ok and
    400 NoSegment are healthy; after recovery /ready is 200 again without a restart."""
    seen = []
    for nearest, want in (((400, "NoSegment"), 200), ((500, "InternalError"), 503),
                          ((200, "InternalError"), 503), ((503, "Ok"), 503),
                          ((400, "InvalidQuery"), 503), ((200, "Ok"), 200)):
        FakeOsrm.nearest = nearest
        ready = stub_svc.request("GET", "/ready")
        assert ready.status == want, (nearest, ready.text)
        assert ready.json["checks"] == {"osrm": "up" if want == 200 else "down"}
        seen.append(f"{nearest[0]} {nearest[1]} → {ready.status}")
    record("osrm-stub", "D2: /ready при ответах OSRM на /nearest",
           "500 InternalError → 503, после восстановления 200", "; ".join(seen))


# --- review round 2 (Codex, c95cfc5) --------------------------------------------------------

def test_d4_code_not_a_string(stub_svc, tokens, contract):
    """D4: HTTP 500 {"code": []} used to raise TypeError (unhashable list) -> 500.
    A code that is not a string is an engine error like any other broken answer."""
    seen = []
    for mode, bad in (("codelist", []), ("codedict", {})):
        FakeOsrm.modes = {key(st(2)["location"]): mode}  # one station
        resp = stub_svc.request("POST", DETOURS, token=tokens["planner"],
                                body={"origin": O, "destination": D, "stations": [st(1), st(2)]})
        assert resp.status == 200, (mode, resp.text)
        assert_contract(contract, DETOURS, "POST", resp)
        assert [r["status"] for r in resp.json["results"]] == ["ok", "error"], mode
        FakeOsrm.modes = {key(O): mode}  # base route
        for path, body in ((ROUTES, {"origin": O, "destination": D}),
                           (DETOURS, {"origin": O, "destination": D, "stations": [st(1)]})):
            resp = stub_svc.request("POST", path, token=tokens["planner"], body=body)
            assert resp.status == 502 and resp.code == "osrm_error", (mode, path, resp.text)
            assert_contract(contract, path, "POST", resp)
        FakeOsrm.modes = {}
        FakeOsrm.nearest = (500, bad)  # readiness probe
        ready = stub_svc.request("GET", "/ready")
        assert ready.status == 503 and ready.json["checks"] == {"osrm": "down"}, (mode, ready.text)
        FakeOsrm.nearest = (200, "Ok")  # recovered
        ready = stub_svc.request("GET", "/ready")
        assert ready.status == 200 and ready.json["checks"] == {"osrm": "up"}, (mode, ready.text)
        seen.append(f"code={bad!r}: станция error, база 502, /ready 503 → 200")
    assert "unhashable" not in stub_svc.log_path.read_text()
    record("osrm-stub", "D4: HTTP 500 {\"code\": []} и {\"code\": {}}",
           "станция error (200), база 502 osrm_error, /ready 503 → 200", "; ".join(seen))

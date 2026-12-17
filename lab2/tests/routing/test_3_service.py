"""Service criteria from the backlog: own start, environment configuration, OpenAPI,
/health and /ready, access, wrong input, logs with request_id, no secrets in logs."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from conftest import SERVICE_DIR, assert_contract, new_request_id, record

DETOURS, ROUTES = "/internal/v1/detours", "/internal/v1/routes"
O, D = {"lat": 47.1585, "lon": 27.6014}, {"lat": 45.696, "lon": 27.183}
ST = {"station_id": "st-detour-demo", "location": {"lat": 46.57, "lon": 26.91}}


def test_health_ready_openapi(fixture_svc):
    assert fixture_svc.request("GET", "/health").json == {"status": "ok", "service": "routing"}
    ready = fixture_svc.request("GET", "/ready")
    assert ready.status == 200 and ready.json == {"status": "ready", "service": "routing",
                                                  "checks": {"fixture": "up"}}
    spec = fixture_svc.request("GET", "/openapi.json").json
    assert set(spec["paths"]) >= {ROUTES, DETOURS, "/health", "/ready"}


def test_ready_with_osrm(stub_svc):
    ready = stub_svc.request("GET", "/ready")
    assert ready.status == 200 and ready.json["checks"] == {"osrm": "up"}


@pytest.mark.parametrize("token,code", [(None, "token_missing"), ("user", "token_invalid"),
                                        ("expired", "token_expired")])
def test_service_token_only(fixture_svc, tokens, contract, token, code):
    resp = fixture_svc.request("POST", ROUTES, token=tokens.get(token),
                               body={"origin": O, "destination": D})
    assert resp.status == 401 and resp.code == code, resp.text
    assert_contract(contract, ROUTES, "POST", resp)


@pytest.mark.parametrize("body,status,code", [
    ({"origin": O}, 422, "validation_failed"),
    ({"origin": O, "destination": {"lat": 91, "lon": 0}}, 422, "validation_failed"),
    ({"origin": O, "destination": {"lat": "45.6", "lon": 27.1}}, 400, "bad_request"),
    ({"origin": O, "destination": D, "via": []}, 400, "unknown_field"),
])
def test_routes_bad_input(fixture_svc, tokens, contract, body, status, code):
    resp = fixture_svc.request("POST", ROUTES, token=tokens["planner"], body=body)
    assert (resp.status, resp.code) == (status, code), resp.text
    assert_contract(contract, ROUTES, "POST", resp)


def test_routes_not_json(fixture_svc, tokens):
    resp = fixture_svc.request("POST", ROUTES, token=tokens["planner"], raw=b"{not json")
    assert (resp.status, resp.code) == (400, "bad_request")


@pytest.mark.parametrize("stations,status", [([], 422), ([ST] * 2, 422),
                                             ([{**ST, "station_id": f"st-{i}"} for i in range(26)], 422),
                                             ([{**ST, "station_id": "ST-1"}], 422),
                                             ([{"station_id": "st-1"}], 422)])
def test_detours_bad_input(fixture_svc, tokens, contract, stations, status):
    resp = fixture_svc.request("POST", DETOURS, token=tokens["planner"],
                               body={"origin": O, "destination": D, "stations": stations})
    assert resp.status == status and resp.code == "validation_failed", resp.text
    assert_contract(contract, DETOURS, "POST", resp)


def test_25_stations_accepted(fixture_svc, tokens):
    stations = [{**ST, "station_id": f"st-node-{i}"} for i in range(25)]
    resp = fixture_svc.request("POST", DETOURS, token=tokens["planner"],
                               body={"origin": O, "destination": D, "stations": stations})
    assert resp.status == 200 and len(resp.json["results"]) == 25


def test_log_lines_and_request_id(fixture_svc, tokens):
    rid = new_request_id()
    fixture_svc.request("POST", DETOURS, token=tokens["planner"],
                        body={"origin": O, "destination": D, "stations": [ST]},
                        headers={"X-Request-ID": rid})
    lines = [l for l in fixture_svc.log_lines() if l.get("request_id") == rid]
    assert {"detours_done", "request"} <= {l["message"] for l in lines}
    for line in lines:
        assert {"timestamp", "service", "level", "request_id", "message"} <= set(line)
        assert line["service"] == "routing"
    text = fixture_svc.log_path.read_text()
    assert tokens["planner"] not in text and "Bearer" not in text
    # Positions are personal data: coordinates never reach the log.
    assert "47.1585" not in text and "27.6014" not in text
    # An invalid X-Request-ID is replaced by a fresh UUID.
    resp = fixture_svc.request("GET", "/health", headers={"X-Request-ID": "not-a-uuid"})
    assert resp.headers["X-Request-ID"] != "not-a-uuid" and len(resp.headers["X-Request-ID"]) == 36
    record("fixture", "лог detours", "timestamp, service, level, request_id, message; без токена и координат",
           json.dumps([l for l in lines if l["message"] == "detours_done"][0], ensure_ascii=False))


@pytest.mark.parametrize("env,missing", [
    ({"ROUTING_ENGINE": ""}, "ROUTING_ENGINE"),
    ({"ROUTING_ENGINE": "osrm", "OSRM_URL": ""}, "OSRM_URL"),
    ({"ROUTING_ENGINE": "fixture", "ROUTING_FIXTURE_FILE": ""}, "ROUTING_FIXTURE_FILE"),
    ({"ROUTING_ENGINE": "graphhopper"}, "ROUTING_ENGINE must be osrm or fixture"),
    ({"ROUTING_ENGINE": "osrm", "OSRM_URL": "http://x", "OSRM_TIMEOUT_S": "0"}, "OSRM_TIMEOUT_S must be > 0"),
    ({"ROUTING_ENGINE": "osrm", "OSRM_URL": "http://x", "JWKS_URL": ""}, "JWKS_URL"),
])
def test_config_errors_name_the_variable(env, missing):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("ROUTING_", "OSRM_"))}
    full = {**base, "SERVICE_NAME": "routing", "JWKS_URL": "http://127.0.0.1:1/jwks.json",
            "JWT_ISSUER": "frp-auth", **env}
    proc = subprocess.run([sys.executable, "-c", "import app.main"], cwd=SERVICE_DIR, env=full,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0
    assert missing in proc.stderr, proc.stderr[-500:]


def test_d3_published_detour_result_schema(fixture_svc):
    """D3: /openapi.json of the process says what the contract says: status=ok requires the
    five numbers, and none of them may be null (make contracts K4 compares the rest)."""
    spec = fixture_svc.request("GET", "/openapi.json").json
    model = spec["components"]["schemas"]["DetourResult"]
    five = ["distance_to_station_m", "duration_to_station_s", "distance_via_station_m",
            "duration_via_station_s", "detour_s"]
    assert model["if"] == {"properties": {"status": {"const": "ok"}}}
    assert model["then"] == {"required": five}
    for name in five:
        prop = model["properties"][name]
        assert prop["type"] == "number" and "anyOf" not in prop and "default" not in prop, prop

"""B5 (#6) part 4: the service acceptance list of the backlog for planner.

Own start command and configuration from the environment, OpenAPI, /health and /ready,
wrong input, rights, missing resource, own database failure, the access component down,
logs with timestamp, service, level, request_id, message and without secrets.
"""
from __future__ import annotations

import json
import subprocess
import sys
import uuid

from conftest import (CLIENTS, DIRS, Auth, Service, assert_contract, fact, plan_body)


def test_health_and_ready(stand):
    h = stand.planner.request("GET", "/health")
    assert h.status == 200 and h.json == {"status": "ok", "service": "planner"}
    r = stand.planner.request("GET", "/ready")
    # B6: the broker is shown but not required (no broker in this stand)
    assert r.status == 200 and r.json == {"status": "ready", "service": "planner",
                                          "checks": {"database": "up", "broker": "down"}}


def test_openapi_has_the_contract_paths(stand):
    doc = stand.planner.request("GET", "/openapi.json").json
    assert set(doc["paths"]) == {"/v1/plans", "/v1/plans/{plan_id}", "/internal/v1/plans/{plan_id}",
                                 "/health", "/ready"}
    assert "Plan" in doc["components"]["schemas"]


def test_tokens(stand, tokens, contract):
    cases = {"без токена": (None, "token_missing"), "просрочен": (tokens["expired"], "token_expired"),
             "сервисный вместо пользователя": (tokens["trip"], "token_invalid")}
    for name, (token, code) in cases.items():
        r = stand.planner.request("POST", "/v1/plans", token=token, body=plan_body())
        assert (r.status, r.code) == (401, code), name
        assert_contract(contract, "/v1/plans", "POST", r)


def test_wrong_input(stand, tokens, contract):
    cases = [
        ("не JSON", None, b"{not json", 400, "bad_request"),
        ("owner_id", plan_body(owner_id="x"), None, 400, "owner_id_forbidden"),
        ("лишнее поле", plan_body(extra=1), None, 400, "unknown_field"),
        ("строка вместо числа", plan_body(reserve_l="5"), None, 400, "bad_request"),
        ("null в необязательном", {**plan_body(), "corridor_buffer_m": None}, None, 400, "bad_request"),
        ("лимит 121 мин", plan_body(max_detour_min=121), None, 422, "validation_failed"),
        ("резерв < 0", plan_body(reserve_l=-1), None, 422, "validation_failed"),
        ("широта 91", plan_body(origin={"lat": 91, "lon": 27}), None, 422, "validation_failed"),
        ("vehicle и vehicle_id", plan_body(vehicle_id=str(uuid.uuid4())), None, 422, "validation_failed"),
        ("ни vehicle, ни vehicle_id", plan_body(vehicle=None), None, 422, "validation_failed"),
        ("литры и проценты", plan_body(fuel={"fuel_l": 10, "fuel_pct": 50}), None, 422, "validation_failed"),
        ("время без смещения", plan_body(departure_at="2026-12-15T08:00:00"), None, 422, "validation_failed"),
        ("30 февраля", plan_body(departure_at="2026-02-30T08:00:00+02:00"), None, 422, "validation_failed"),
        ("vehicle_id не UUID", plan_body(vehicle=None, vehicle_id="ABC"), None, 400, "bad_request"),
        # Codex review of 312faa7, D3: RFC 3339 offsets are 00–23 hours, 00–59 minutes
        ("смещение +02:60", plan_body(departure_at="2026-12-15T08:00:00+02:60"), None, 422, "validation_failed"),
        ("смещение -00:99", plan_body(departure_at="2026-12-15T08:00:00-00:99"), None, 422, "validation_failed"),
        ("смещение +24:00", plan_body(departure_at="2026-12-15T08:00:00+24:00"), None, 422, "validation_failed"),
        # D4: the arrival must stay inside the calendar (both ends)
        ("9999-12-31T23:59Z", plan_body(departure_at="9999-12-31T23:59:00Z"), None, 422, "validation_failed"),
        ("0001-01-01T00:00+05:00", plan_body(departure_at="0001-01-01T00:00:00+05:00"), None, 422,
         "validation_failed"),
    ]
    # D5: vehicle's number range for every number of the body (0 or 1e-30 ≤ |x| < 1e31,
    # ≤ 34 significant digits), refused here with 400 before any dependency
    for name, literal, field in (("1e-31 л", "1e-31", "fuel_l"), ("резерв 1e31", "1e31", "reserve_l"),
                                 ("35 цифр", "1.0000000000000000000000000000000001", "reserve_l"),
                                 ("целое 10^31", "1" + "0" * 31, "reserve_l")):
        body = plan_body(fuel={"fuel_l": "X"} if field == "fuel_l" else {"fuel_l": 25},
                         **({"reserve_l": "X"} if field == "reserve_l" else {}))
        cases.append((name, None, json.dumps(body).replace('"X"', literal).encode(), 400, "bad_request"))
    for name, body, raw, status, code in cases:
        r = stand.planner.request("POST", "/v1/plans", token=tokens["a"], body=body, raw=raw)
        assert (r.status, r.code) == (status, code), f"{name}: {r.status} {r.text[:200]}"
        assert_contract(contract, "/v1/plans", "POST", r)
    assert not stand.proxy["routing"].paths  # wrong input never reaches a dependency
    fact(f"неверный ввод ({len(cases)} случаев)", "400 синтаксис, 422 смысл, зависимости не вызваны",
         "все коды совпали, routing не вызывался")


def test_unknown_plan_id_spelling_is_404(stand, tokens):
    for pid in ("not-a-uuid", str(uuid.uuid4()).upper()):
        r = stand.planner.request("GET", f"/v1/plans/{pid}", token=tokens["a"])
        assert (r.status, r.code) == (404, "plan_not_found")


def test_own_database_down(stand, tokens, contract):
    # Same planner, its DATABASE_URL points at a closed port: the process lives (/health),
    # is not ready, and answers 503 instead of pretending to have stored a plan.
    env = {**stand.planner_env,
           "DATABASE_URL": "postgresql://planner_svc:wrong@127.0.0.1:1/planner_db",
           "DB_TIMEOUT_S": "1", "DB_QUERY_TIMEOUT_S": "1"}
    svc = Service("planner", env).start(wait="/health")
    try:
        ready = svc.request("GET", "/ready")
        assert ready.status == 503 and ready.json["checks"] == {"database": "down", "broker": "down"}
        post = svc.request("POST", "/v1/plans", token=tokens["a"], body=plan_body())
        assert (post.status, post.code) == (503, "database_unavailable")
        assert_contract(contract, "/v1/plans", "POST", post)
        get = svc.request("GET", f"/v1/plans/{uuid.uuid4()}", token=tokens["a"])
        assert (get.status, get.code) == (503, "database_unavailable")
        assert "wrong" not in post.text + get.text + svc.log_path.read_text()  # no password leaks
        fact("БД planner недоступна", "/ready 503, POST/GET 503 database_unavailable",
             f"/ready {ready.status}, POST {post.status} {post.code}, GET {get.status}")
    finally:
        svc.stop()


def test_access_component_down_for_service_token(stand, tokens, contract):
    # A fresh planner has no cached service token; auth refuses → 503 not_ready, not 500.
    svc = Service("planner", stand.planner_env).start()
    try:
        Auth.down = True
        r = svc.request("POST", "/v1/plans", token=tokens["a"], body=plan_body())
        assert (r.status, r.code) == (503, "not_ready")
        assert_contract(contract, "/v1/plans", "POST", r)
        Auth.down = False
        assert svc.request("POST", "/v1/plans", token=tokens["a"], body=plan_body()).status == 200
    finally:
        Auth.down = False
        svc.stop()


def test_missing_configuration_names_the_variable_without_values():
    env = {"SERVICE_NAME": "planner", "JWKS_URL": "http://127.0.0.1:1/jwks.json", "JWT_ISSUER": "frp-auth",
           "DATABASE_URL": "postgresql://planner_svc:secret-value@127.0.0.1:1/planner_db",
           "ROUTING_URL": "http://r", "CATALOG_URL": "http://c", "VEHICLE_URL": "http://v",
           "AUTH_TOKEN_URL": "http://a/token", "PATH": "/usr/local/bin:/usr/bin:/bin"}
    proc = subprocess.run([sys.executable, "-c", "import app.main"], cwd=DIRS["planner"], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0
    assert "PLANNER_CLIENT_SECRET" in proc.stderr and "secret-value" not in proc.stderr
    env["PLANNER_CLIENT_SECRET"], env["ROUTING_TIMEOUT_S"] = "x", "0"
    proc = subprocess.run([sys.executable, "-c", "import app.main"], cwd=DIRS["planner"], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and "ROUTING_TIMEOUT_S must be > 0" in proc.stderr
    # B6: the broker address is required too, named without its value
    del env["ROUTING_TIMEOUT_S"]
    proc = subprocess.run([sys.executable, "-c", "import app.main"], cwd=DIRS["planner"], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and "RABBITMQ_URL" in proc.stderr
    env["RABBITMQ_URL"] = "amqp://frp:secret-broker@127.0.0.1:1/frp"
    # the contract's budget is the default: routing 3 s, catalog and vehicle 2 s
    code = ("import app.main as m; c = m.deps.cfg; "
            "print(c.routing_timeout_s, c.catalog_timeout_s, c.vehicle_timeout_s, m.BATCH_SIZE, m.MAX_BATCHES)")
    proc = subprocess.run([sys.executable, "-c", code], cwd=DIRS["planner"], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split()[-5:] == ["3.0", "2.0", "2.0", "25", "4"]


def test_logs_are_json_with_request_id_and_no_secrets(stand, tokens):
    lines = stand.planner.log_lines()
    assert lines and all("_raw" not in l for l in lines)
    for l in lines:
        assert {"timestamp", "service", "level", "request_id", "message"} <= set(l)
        assert l["service"] == "planner"
    text = stand.planner.log_path.read_text()
    for secret in (tokens["a"], CLIENTS["svc:planner"], "Bearer "):
        assert secret not in text
    # coordinates of the driver are personal data: not in the planner log
    assert "47.1585" not in text and "27.6014" not in text
    requests = [l for l in lines if l["message"] == "request"]
    assert requests and all(json.dumps(l).count("path") == 1 for l in requests)

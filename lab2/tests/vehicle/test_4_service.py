"""Service acceptance (backlog «Как принимается каждый сервис») for vehicle."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
import uuid

import pytest

from conftest import RANGE_CASES, SERVICE_DIR, Vehicle, assert_contract

CAR = {"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": 7}


def test_health_and_ready(vehicle, contract):
    health = vehicle.request("GET", "/health")
    assert (health.status, health.json) == (200, {"status": "ok", "service": "vehicle"})
    ready = vehicle.request("GET", "/ready")
    assert ready.status == 200 and ready.json["checks"] == {"database": "up"}
    assert_contract(contract, "/ready", "get", ready)


def test_request_id_echoed_and_in_every_log_line(vehicle, tokens):
    rid = str(uuid.uuid4())
    resp = vehicle.request("POST", "/v1/range", token=tokens["a"], headers={"X-Request-ID": rid},
                           body={**CAR, "reserve_l": 5, "fuel": {"fuel_l": 25}, "distances_m": [1]})
    assert resp.headers["X-Request-ID"] == rid
    mine = [l for l in vehicle.log_lines() if l.get("request_id") == rid]
    assert {l["message"] for l in mine} >= {"range_computed", "request"}
    for line in mine:
        assert {"timestamp", "service", "level", "request_id", "message"} <= set(line)
        assert line["service"] == "vehicle"
    bad = vehicle.request("GET", "/v1/vehicle-models", token=tokens["a"],
                          headers={"X-Request-ID": "not-a-uuid"})
    assert uuid.UUID(bad.headers["X-Request-ID"])  # replaced by a fresh UUID


def test_logs_have_no_tokens_or_fuel_values(vehicle, tokens):
    text = vehicle.log_path.read_text()
    for name in ("a", "b", "planner"):
        assert tokens[name] not in text
    assert "Bearer" not in text and "Москвич" not in text  # bodies are not logged


def test_errors_do_not_leak_internals(vehicle, tokens):
    resp = vehicle.request("POST", "/v1/vehicles", token=tokens["a"], raw=b'{"tank_l": [}')
    assert resp.status == 400
    for word in ("Traceback", "psycopg", "vehicle_svc", "5432", "File \""):
        assert word not in resp.text


def test_unknown_path_and_method(vehicle, tokens):
    assert vehicle.request("GET", "/v1/nothing", token=tokens["a"]).code == "vehicle_not_found"
    assert vehicle.request("DELETE", "/v1/vehicle-models", token=tokens["a"]).status == 400


def test_openapi_is_served(vehicle):
    spec = vehicle.request("GET", "/openapi.json").json
    assert {"/v1/vehicle-models", "/v1/vehicles", "/v1/vehicles/{vehicle_id}", "/v1/range",
            "/health", "/ready"} <= set(spec["paths"])
    assert set(spec["paths"]["/v1/vehicles/{vehicle_id}"]) == {"get", "patch"}
    security = spec["paths"]["/v1/range"]["post"]["security"]
    assert sorted(k for req in security for k in req) == ["serviceBearer", "userBearer"]


def test_missing_configuration_names_the_variable():
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "JWKS_URL")}
    env.update(SERVICE_NAME="vehicle", JWT_ISSUER="frp-auth",
               DATABASE_URL="postgresql://vehicle_svc:do-not-print@127.0.0.1:1/vehicle_db")
    proc = subprocess.run([sys.executable, "-c", "import app.main"], cwd=SERVICE_DIR, env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and "JWKS_URL" in proc.stderr
    assert "do-not-print" not in proc.stderr


def test_service_does_not_read_the_expected_answers():
    """The cases file is the test's oracle: the service code never mentions or reads it."""
    for path in SERVICE_DIR.rglob("*"):
        if path.is_file() and path.suffix in (".py", ".sql", ""):
            assert "range-cases" not in path.read_text(errors="ignore"), path
    assert not (SERVICE_DIR / RANGE_CASES.name).exists()


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class BlackHole:
    """Accepts TCP connections and never answers: a frozen database server."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(50)
        self.port = self.sock.getsockname()[1]
        self.conns = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                self.conns.append(self.sock.accept()[0])
            except OSError:
                return

    def close(self):
        self.sock.close()
        for c in self.conns:
            c.close()


@pytest.mark.parametrize("kind", ["down", "frozen"])
def test_database_unavailable_gives_503_quickly(migrated, jwks_url, tokens, contract, kind):
    hole = BlackHole() if kind == "frozen" else None
    port = hole.port if hole else _closed_port()
    svc = Vehicle(jwks_url, f"postgresql://vehicle_svc:x@127.0.0.1:{port}/vehicle_db").start(
        wait_ready=False)
    try:
        assert svc.request("GET", "/health").status == 200  # the process lives without its DB
        started = time.monotonic()
        ready = svc.request("GET", "/ready")
        ready_s = time.monotonic() - started
        assert (ready.status, ready.json["checks"]) == (503, {"database": "down"})
        assert_contract(contract, "/ready", "get", ready)
        vid = str(uuid.uuid4())
        for method, path, template, body in (
            ("GET", "/v1/vehicle-models?make=Dacia", "/v1/vehicle-models", None),
            ("POST", "/v1/vehicles", "/v1/vehicles", CAR),
            ("GET", f"/v1/vehicles/{vid}", "/v1/vehicles/{vehicle_id}", None),
            ("PATCH", f"/v1/vehicles/{vid}", "/v1/vehicles/{vehicle_id}", {"tank_l": 40}),
            ("POST", "/v1/range", "/v1/range",
             {**CAR, "reserve_l": 5, "fuel": {"fuel_l": 25}, "distances_m": []}),
        ):
            started = time.monotonic()
            resp = svc.request(method, path, token=tokens["a"], body=body)
            took = time.monotonic() - started
            assert (resp.status, resp.code) == (503, "database_unavailable"), (path, resp.text)
            assert_contract(contract, template, method, resp)
            assert took < 4.0, f"{kind}: {path} answered in {took:.1f} s"
            assert "psycopg" not in resp.text and "127.0.0.1" not in resp.text
        assert ready_s < 3.0, f"{kind}: /ready answered in {ready_s:.1f} s"
        logged = [l for l in svc.log_lines() if l.get("message") == "database_unavailable"]
        assert logged and all(l["level"] == "error" for l in logged)
        assert all("request_id" in l for l in logged)
    finally:
        svc.stop()
        if hole:
            hole.close()


def test_migrations_are_idempotent(migrated):
    from conftest import DB_URL
    env = {**os.environ, "SERVICE_NAME": "vehicle", "DATABASE_URL": DB_URL}
    proc = subprocess.run([sys.executable, "-m", "frp_platform.migrate", "migrations"],
                          cwd=SERVICE_DIR, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr  # second run: nothing new, same checksums

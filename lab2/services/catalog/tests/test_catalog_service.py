"""Service acceptance (backlog): own launch, env config, /health, /ready, DB failures and
timeouts, errors without internals, JSON logs with request_id."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
import uuid

import pytest

from conftest import SERVICE_DIR, Catalog


def test_health_and_ready(catalog, contract):
    health = catalog.request("GET", "/health")
    ready = catalog.request("GET", "/ready")
    assert (health.status, health.json) == (200, {"status": "ok", "service": "catalog"})
    assert (ready.status, ready.json) == (200, {"status": "ready", "service": "catalog",
                                                "checks": {"database": "up"}})
    assert not list(contract("/health", "GET", 200).iter_errors(health.json))
    assert not list(contract("/ready", "GET", 200).iter_errors(ready.json))


def test_request_id_is_echoed_and_logged(catalog, tokens):
    rid = str(uuid.uuid4())
    resp = catalog.request("GET", "/v1/stations?lat=47.1585&lon=27.6014&radius_m=1000",
                           token=tokens["user"], headers={"X-Request-ID": rid})
    assert resp.headers["X-Request-ID"] == rid
    bad = catalog.request("GET", "/v1/stations?lat=91&lon=27&radius_m=1", token=tokens["user"],
                          headers={"X-Request-ID": "not-a-uuid"})
    assert bad.json["request_id"] == bad.headers["X-Request-ID"] != "not-a-uuid"
    time.sleep(0.2)
    lines = [l for l in catalog.log_lines() if l.get("request_id") == rid]
    assert lines, "the request is not in the log"
    for line in catalog.log_lines():
        assert {"timestamp", "service", "level", "request_id", "message"} <= line.keys(), line
        assert line["service"] == "catalog"


def test_logs_have_no_tokens_or_coordinates(catalog, tokens):
    catalog.request("GET", "/v1/stations?lat=47.1585&lon=27.6014&radius_m=1000", token=tokens["user"])
    text = catalog.log_path.read_text()
    for token in tokens.values():
        assert token not in text
    # The driver's position is personal data: the query string is not logged.
    assert "47.1585" not in text and "radius_m" not in text


def test_errors_do_not_leak_internals(catalog, tokens):
    for path in ("/v1/stations?bbox=a,b,c,d", "/v1/stations/st-node-999",
                 "/v1/stations?lat=1&lon=1&radius_m=1&limit=0"):
        resp = catalog.request("GET", path, token=tokens["user"])
        assert resp.headers["Content-Type"].startswith("application/problem+json")
        for leak in ("Traceback", "psycopg", "SELECT", "postgresql://", "stations s"):
            assert leak not in resp.text


def test_unknown_path_and_method(catalog, tokens):
    assert catalog.request("GET", "/v1/nothing", token=tokens["user"]).status == 404
    assert catalog.request("DELETE", "/v1/stations/st-node-42", token=tokens["user"]).status == 400


def test_openapi_is_served(catalog):
    spec = catalog.request("GET", "/openapi.json").json
    assert set(spec["paths"]) >= {"/v1/stations", "/v1/stations/{station_id}",
                                  "/internal/v1/stations/corridor", "/internal/v1/stations/batch",
                                  "/health", "/ready"}


def test_missing_configuration_names_the_variable():
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CATALOG_", "DATABASE_URL"))}
    env.update(SERVICE_NAME="catalog", JWKS_URL="http://127.0.0.1:1/jwks", JWT_ISSUER="frp-auth",
               DATABASE_URL="postgresql://catalog_svc:do-not-print@127.0.0.1:1/catalog_db")
    proc = subprocess.run([sys.executable, "-c", "import app.main"], cwd=SERVICE_DIR, env=env,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0
    assert "CATALOG_BATCH_CALLERS" in proc.stderr
    assert "do-not-print" not in proc.stderr


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]  # closed again when the block ends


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
    svc = Catalog(jwks_url, f"postgresql://catalog_svc:x@127.0.0.1:{port}/catalog_db").start(wait_ready=False)
    try:
        assert svc.request("GET", "/health").status == 200  # process lives without its DB
        started = time.monotonic()
        ready = svc.request("GET", "/ready")
        ready_s = time.monotonic() - started
        assert (ready.status, ready.json["checks"]) == (503, {"database": "down"})
        assert not list(contract("/ready", "GET", 503).iter_errors(ready.json))
        for method, path, token, body in (
            ("GET", "/v1/stations?lat=47.1585&lon=27.6014&radius_m=1000", "user", None),
            ("GET", "/v1/stations/st-node-42", "user", None),
            ("POST", "/internal/v1/stations/corridor", "planner",
             {"geometry": {"type": "LineString", "coordinates": [[27.7, 47.0], [27.7, 46.7]]}, "buffer_m": 1000}),
            ("POST", "/internal/v1/stations/batch", "import",
             {"import_id": str(uuid.uuid4()), "upserts": [], "deletes": [{"osm_type": "node", "osm_id": 1}]}),
        ):
            started = time.monotonic()
            resp = svc.request(method, path, token=tokens[token], body=body)
            took = time.monotonic() - started
            assert (resp.status, resp.code) == (503, "database_unavailable"), (path, resp.text)
            assert resp.headers.get("Retry-After") == "5"
            template = "/v1/stations/{station_id}" if path.startswith("/v1/stations/") else path.split("?")[0]
            assert not list(contract(template, method, 503).iter_errors(resp.json))
            assert took < 4.0, f"{kind}: {path} answered in {took:.1f} s"
        assert ready_s < 3.0, f"{kind}: /ready answered in {ready_s:.1f} s"
        logged = [l for l in svc.log_lines() if l.get("message") == "database_unavailable"]
        assert logged and all(l["level"] == "error" for l in logged)
    finally:
        svc.stop()
        if hole:
            hole.close()

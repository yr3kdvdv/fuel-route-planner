"""Live-process fixtures for planner (B5, #6; make test).

The tests never import the service for these checks: they start real processes (uvicorn)
of planner, catalog, vehicle and routing and talk to them over HTTP, exactly as in compose:

    test ──HTTP──▶ planner ──▶ fault proxy ──▶ vehicle  (vehicle_db)
                            ──▶ fault proxy ──▶ routing  (fixed-data adapter, planner graph)
                            ──▶ fault proxy ──▶ catalog  (catalog_db, PostGIS)

A tiny in-test access component serves JWKS and issues service tokens to known clients
(svc:planner, svc:import) for a client secret, like lab2/auth. The catalog is filled through
its own API (POST /internal/v1/stations/batch as svc:import), never through its tables. The
fault proxies pass requests through unchanged until a test switches them to "slow", "reset",
an HTTP error, or rewrites some detour results to timeout/error. Nothing here is a secret:
keys, passwords and databases live for one run only.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.jsonschema import DRAFT202012

_HERE = Path(__file__).resolve()
_LAB2 = _HERE.parents[min(2, len(_HERE.parents) - 1)]
DIRS = {name: Path(os.environ.get(f"{name.upper()}_DIR") or _LAB2 / "services" / name)
        for name in ("planner", "catalog", "vehicle", "routing")}
DATA = _HERE.parent / "data"
CONTRACTS = Path(os.environ.get("CONTRACTS_DIR") or _LAB2 / "contracts") / "openapi"
DB = {name: os.environ.get(f"{name.upper()}_TEST_DATABASE_URL", "")
      for name in ("catalog", "vehicle", "planner")}
ISSUER, USER_AUD, INTERNAL_AUD = "frp-auth", "frp-api", "frp-internal"
KID = "test-key"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
USER_A, USER_B = "user-a-" + uuid.uuid4().hex[:8], "user-b-" + uuid.uuid4().hex[:8]
CLIENTS = {"svc:planner": uuid.uuid4().hex, "svc:import": uuid.uuid4().hex}
STATIONS = json.loads((DATA / "planner-stations.json").read_text(encoding="utf-8"))
ORIGIN = {"lat": 47.1585, "lon": 27.6014}
DESTINATION = STATIONS["destination"]
DEPARTURE = "2026-12-15T08:00:00+02:00"  # Tuesday, Europe/Bucharest
PETROL_50 = {"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": 7}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_token(sub: str, aud: str, *, exp_in: int = 300) -> str:
    now = int(time.time())
    return jwt.encode({"sub": sub, "aud": aud, "iss": ISSUER, "iat": now, "exp": now + exp_in},
                      KEY, algorithm="RS256", headers={"kid": KID})


def plan_body(**over) -> dict:
    body = {"origin": ORIGIN, "destination": DESTINATION, "departure_at": DEPARTURE,
            "vehicle": PETROL_50, "fuel": {"fuel_l": 25}, "reserve_l": 5, "max_detour_min": 10}
    body.update(over)
    return {k: v for k, v in body.items() if v is not None}


# --- HTTP helpers --------------------------------------------------------------------------

class _Quiet(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status: int, body: bytes, ctype: str = "application/json"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))


def _serve(handler) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Auth(_Quiet):
    """JWKS + POST /token {client_id, client_secret} → {access_token, expires_in}."""
    jwks = b""
    issued: list[str] = []
    down = False

    def do_GET(self):  # noqa: N802
        self.reply(200, self.jwks)

    def do_POST(self):  # noqa: N802
        req = json.loads(self.body() or b"{}")
        if Auth.down:
            return self.reply(503, b'{"code":"not_ready"}')
        if CLIENTS.get(req.get("client_id")) != req.get("client_secret"):
            return self.reply(401, b'{"code":"token_invalid"}')
        Auth.issued.append(req["client_id"])
        token = make_token(req["client_id"], INTERNAL_AUD)
        self.reply(200, json.dumps({"access_token": token, "token_type": "Bearer",
                                    "expires_in": 300}).encode())


class FaultProxy:
    """HTTP pass-through to one dependency with switchable faults.

    mode: "pass" | "slow" (sleep `delay` s, then pass) | "reset" (close the connection, no
    answer) | an int (answer that HTTP status with a problem body).
    detour_status: {station_id: "timeout"|"error"} rewrites those /detours results.
    fault_path: when set, the fault applies only to paths ending with it (e.g. "/detours").
    """

    def __init__(self, name: str):
        self.name, self.target = name, ""
        self.mode, self.delay, self.detour_status, self.fault_path = "pass", 0.0, {}, None
        self.paths: list[str] = []
        self.headers: list[dict] = []
        proxy = self

        class Handler(_Quiet):
            def do_POST(self):  # noqa: N802
                proxy._handle(self)

            def do_GET(self):  # noqa: N802
                proxy._handle(self)

        self.server = _serve(Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def reset(self):
        self.mode, self.delay, self.detour_status, self.fault_path = "pass", 0.0, {}, None
        self.paths.clear()
        self.headers.clear()

    def _handle(self, h: _Quiet):
        raw = h.body() if h.command == "POST" else None
        self.paths.append(h.path)
        self.headers.append({k.lower(): v for k, v in h.headers.items()})
        mode = self.mode if self.fault_path is None or h.path.endswith(self.fault_path) else "pass"
        if mode == "reset":
            h.close_connection = True
            h.connection.shutdown(socket.SHUT_RDWR)
            return
        if isinstance(mode, int):
            body = json.dumps({"type": "about:blank", "title": "fault", "status": mode,
                               "detail": "injected", "code": "injected",
                               "request_id": h.headers.get("X-Request-ID", "-")}).encode()
            return h.reply(mode, body, "application/problem+json")
        if mode == "slow":
            time.sleep(self.delay)
        fwd = {k: v for k, v in h.headers.items() if k.lower() in
               ("authorization", "content-type", "x-request-id", "x-on-behalf-of")}
        req = urllib.request.Request(self.target + h.path, data=raw, method=h.command, headers=fwd)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                status, data, ctype = resp.status, resp.read(), resp.headers.get("Content-Type")
        except urllib.error.HTTPError as err:
            status, data, ctype = err.code, err.read(), err.headers.get("Content-Type")
        if self.detour_status and h.path.endswith("/detours") and status == 200:
            doc = json.loads(data)
            doc["results"] = [{"station_id": r["station_id"], "status": self.detour_status[r["station_id"]]}
                              if r["station_id"] in self.detour_status else r for r in doc["results"]]
            data = json.dumps(doc).encode()
        h.reply(status, data, ctype or "application/json")


class Response:
    def __init__(self, status: int, headers, raw: bytes, elapsed: float = 0.0):
        self.status, self.headers, self.raw, self.elapsed = status, headers, raw, elapsed
        self.text = raw.decode("utf-8", "replace")
        try:
            self.json = json.loads(raw) if raw else None
        except ValueError:
            self.json = None

    @property
    def code(self):
        return self.json.get("code") if isinstance(self.json, dict) else None


class Service:
    """One real service process (uvicorn) with its own log file."""

    def __init__(self, name: str, env: dict, cwd: Path | None = None):
        self.name, self.cwd = name, cwd or DIRS[name]
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log_path = Path(tempfile.mkstemp(prefix=f"{name}-", suffix=".log")[1])
        keep = {k: v for k, v in os.environ.items() if not k.endswith("_TEST_DATABASE_URL")
                and not k.endswith("_DIR") and k != "PG_CONTAINER"}
        self.env = {**keep, "SERVICE_NAME": name, "PORT": str(self.port), "JWT_ISSUER": ISSUER,
                    "JWT_USER_AUDIENCE": USER_AUD, "JWT_INTERNAL_AUDIENCE": INTERNAL_AUD,
                    "LOG_LEVEL": "INFO", "JWKS_REFRESH_COOLDOWN_S": "1", **env}
        self.proc = None

    def start(self, wait: str = "/ready") -> "Service":
        self.log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(self.port), "--no-access-log"],
            cwd=self.cwd, env=self.env, stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"{self.name} exited: " + self.log_path.read_text()[-2000:])
            try:
                if self.request("GET", wait, timeout=2).status == 200:
                    return self
            except OSError:
                pass
            time.sleep(0.2)
        raise RuntimeError(f"{self.name} did not answer {wait} in 30 s: "
                           + self.log_path.read_text()[-2000:])

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(10)
        if self.proc:
            self.log.close()

    def request(self, method: str, path: str, *, token: str | None = None, body=None,
                raw: bytes | None = None, headers: dict | None = None,
                timeout: float = 30) -> Response:
        hdrs = {"Accept": "application/json", **(headers or {})}
        if token:
            hdrs["Authorization"] = "Bearer " + token
        data = raw if body is None else json.dumps(body).encode()
        if data is not None:
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=hdrs)
        started = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return Response(resp.status, resp.headers, resp.read(), time.monotonic() - started)
        except urllib.error.HTTPError as err:
            return Response(err.code, err.headers, err.read(), time.monotonic() - started)

    def log_lines(self) -> list[dict]:
        out = []
        for line in self.log_path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                out.append({"_raw": line})
        return out


def migrate(name: str) -> None:
    if not DB[name]:
        pytest.exit(f"{name.upper()}_TEST_DATABASE_URL is not set: run `make test`", returncode=2)
    proc = subprocess.run([sys.executable, "-m", "frp_platform.migrate", "migrations"],
                          cwd=DIRS[name], env={**os.environ, "SERVICE_NAME": name,
                                               "DATABASE_URL": DB[name]},
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr


# --- the stand -----------------------------------------------------------------------------

class Stand:
    def __init__(self):
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
        jwk.update(kid=KID, use="sig", alg="RS256")
        Auth.jwks = json.dumps({"keys": [jwk]}).encode()
        self.auth = _serve(Auth)
        auth_url = f"http://127.0.0.1:{self.auth.server_port}"
        self.jwks_url, self.token_url = auth_url + "/jwks.json", auth_url + "/token"
        common = {"JWKS_URL": self.jwks_url}
        for name in ("catalog", "vehicle", "planner"):
            migrate(name)
        self.catalog = Service("catalog", {**common, "DATABASE_URL": DB["catalog"],
                                           "CATALOG_BATCH_CALLERS": "svc:import"}).start()
        self.vehicle = Service("vehicle", {**common, "DATABASE_URL": DB["vehicle"],
                                           "ON_BEHALF_ALLOWED_CALLERS": "svc:planner"}).start()
        self.routing = Service("routing", {**common, "ROUTING_ENGINE": "fixture",
                                           "ROUTING_FIXTURE_FILE": str(DATA / "planner-graph.json"),
                                           "ROUTING_MAX_SNAP_M": "1000"}).start()
        self.proxy = {n: FaultProxy(n) for n in ("routing", "catalog", "vehicle")}
        for n, p in self.proxy.items():
            p.target = getattr(self, n).base
        self.planner_env = {
            **common, "DATABASE_URL": DB["planner"], "ON_BEHALF_ALLOWED_CALLERS": "svc:trip",
            "ROUTING_URL": self.proxy["routing"].url, "CATALOG_URL": self.proxy["catalog"].url,
            "VEHICLE_URL": self.proxy["vehicle"].url, "AUTH_TOKEN_URL": self.token_url,
            "PLANNER_CLIENT_ID": "svc:planner", "PLANNER_CLIENT_SECRET": CLIENTS["svc:planner"],
            # Shorter than the contract's 3/2/2 s so that the timeout tests run quickly; the
            # rules are the same (the defaults are checked in test_4 config).
            "ROUTING_TIMEOUT_S": "1.5", "CATALOG_TIMEOUT_S": "1", "VEHICLE_TIMEOUT_S": "1",
            "AUTH_TIMEOUT_S": "1", "PLANNER_TIMEZONE": "Europe/Bucharest",
            # B6: no broker in this stand on purpose (the queue path is make e2e); planner stays
            # ready, /ready shows checks.broker = "down" (contracts/README.md, section 7)
            "RABBITMQ_URL": "amqp://frp:unused@127.0.0.1:1/frp"}
        self.planner = Service("planner", self.planner_env).start()
        self.seed()

    def seed(self):
        token = self.service_token("svc:import")
        r = self.catalog.request("POST", "/internal/v1/stations/batch", token=token,
                                 body={"import_id": str(uuid.uuid4()),
                                       "upserts": STATIONS["upserts"], "deletes": []})
        assert r.status == 200, r.text

    def service_token(self, client: str) -> str:
        req = urllib.request.Request(self.token_url, method="POST",
                                     data=json.dumps({"client_id": client,
                                                      "client_secret": CLIENTS[client]}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read())["access_token"]

    def stop(self):
        for svc in (self.planner, self.routing, self.vehicle, self.catalog):
            svc.stop()


@pytest.fixture(scope="session")
def stand():
    s = Stand()
    yield s
    s.stop()


@pytest.fixture(autouse=True)
def _healthy_dependencies(request):
    yield
    if "stand" in request.fixturenames:
        stand = request.getfixturevalue("stand")
        for p in stand.proxy.values():
            p.reset()
        Auth.down = False


@pytest.fixture(scope="session")
def tokens():
    return {"a": make_token(USER_A, USER_AUD), "b": make_token(USER_B, USER_AUD),
            "trip": make_token("svc:trip", INTERNAL_AUD),
            "import": make_token("svc:import", INTERNAL_AUD),
            "expired": make_token(USER_A, USER_AUD, exp_in=-60)}


@pytest.fixture(scope="session")
def contract():
    """validator(path, method, status): JSON Schema of that response in planner.v1.json."""
    docs = {name: json.loads((CONTRACTS / name).read_text())
            for name in ("common.v1.json", "planner.v1.json")}
    registry = Registry().with_resources(
        (name, DRAFT202012.create_resource(doc)) for name, doc in docs.items())

    def esc(part: str) -> str:
        return part.replace("~", "~0").replace("/", "~1")

    def node(base: str, pointer: str):
        obj = docs[base]
        for part in [p for p in pointer.split("/") if p]:
            obj = obj[part.replace("~1", "/").replace("~0", "~")]
        return obj

    def validator(path: str, method: str, status: int):
        base, pointer = "planner.v1.json", f"/paths/{esc(path)}/{method.lower()}/responses"
        assert str(status) in node(base, pointer), f"{method} {path}: {status} not in contract"
        pointer += f"/{status}"
        while "$ref" in node(base, pointer):
            target, _, pointer = node(base, pointer)["$ref"].partition("#")
            base = target or base
        content = node(base, pointer)["content"]
        media = "application/problem+json" if "application/problem+json" in content else "application/json"
        return Draft202012Validator({"$ref": f"{base}#{pointer}/content/{esc(media)}/schema"},
                                    registry=registry)

    return validator


def assert_contract(contract, path: str, method: str, resp: Response) -> None:
    errors = list(contract(path, method, resp.status).iter_errors(resp.json))
    assert not errors, f"{method} {path} {resp.status}: not the contract: {errors[0].message}"


# --- "input → expectation → fact" table, printed after the run ---------------------------
FACTS: list[tuple[str, str, str]] = []


def fact(case: str, expected: str, actual: str) -> None:
    FACTS.append((case, expected, actual))


def pytest_terminal_summary(terminalreporter):
    if not FACTS:
        return
    tr = terminalreporter
    tr.section("planner: вход → ожидание → факт (реальные HTTP-ответы)")
    for case, expected, actual in FACTS:
        tr.write_line(f"{case} | ожидание: {expected} | факт: {actual}")
